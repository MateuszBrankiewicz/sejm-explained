"""`make report`: a Markdown report about the loaded data. Throw-away databases.

Contract under test (sejm.db.report):
- build_report(conn, term) -> str: Markdown in Polish, only SELECTs, only the given term, one newline at the
  end. The same data gives the same text: no clock, ties are broken by name
    - tables have a header row, `| a | b |` with a `|---|---|` separator; headings and tables are separated by
      one blank line and there is no title above the first section
    - `|` and line breaks in values never break a row; no thousands separators; shares are "33.3%", and
      "0.0%" when the base is 0; a count above 0 that would round to 0.0% is "<0.1%"; an en
      dash when there is no value
    - Zakres: size of the data. The first and the last day are days with statements; days are counted per
      sitting (rows of sitting_day)
    - Mówcy: MPs are counted by mp_id, others by speaker_name (speaker_label when it is NULL). The top 10
      counts only spoken statements, see docs/decyzje.md (2026-12-06); a note says what it does not measure
    - Długość: characters, percentile_disc. A statement is all paragraphs of all its segments joined with
      "\\n", without interjections; one without segments has length 0
    - Braki i dziwne rekordy: count, share of the base, and the earliest example (numeric order)
    - Głosowania, Głosy: by count descending, then by name
- main(): the report on stdout (exactly the text of build_report) and exit code 0; on a database error or a
  term without statements a message on stderr, nothing on stdout and exit code 1. The session is read-only and
  sees one state of the database, also when a load commits in the meantime
"""

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from sejm.db import report
from sejm.db.common import WARSAW
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.db.report import build_report, main

from .conftest import temp_database

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]

ROOT = Path(__file__).parent.parent.parent
DAY = date(2026, 11, 18)
NEXT_DAY = date(2026, 11, 19)
START = datetime(2026, 11, 18, 10, 0, tzinfo=WARSAW)
END = START + timedelta(minutes=5)
MINISTER = "Minister Jan Kos"

SCOPE = "Zakres"
SPEAKERS = "Mówcy"
TOP = "Najczęściej zabierający głos"
LENGTH = "Długość"
ODD = "Braki i dziwne rekordy"
VOTINGS = "Głosowania"
VOTES = "Zapisy głosów"

# "Braki i dziwne rekordy"
EMPTY = "Puste wypowiedzi"
SHORT = "Krótkie wypowiedzi"
NO_START = "Bez godziny rozpoczęcia"
NO_END = "Bez godziny zakończenia"
NO_CLUB = "Wypowiedzi osób z listy posłów bez znanego klubu w tym dniu"
MANY_SPEAKERS = "Wypowiedzi z więcej niż jednym mówcą (zwykle wejście marszałka)"
SHORT_CHUNKS = "Krótkie fragmenty"
SILENT_SITTINGS = "Posiedzenia bez wczytanych wypowiedzi (także przyszłe)"
SILENT_DAYS = "Wczytane dni bez żadnej wypowiedzi"

SPOKEN_LENGTH = "Wypowiedzi wygłoszone"
UNSPOKEN_LENGTH = "Wypowiedzi niewygłoszone"
CHUNK_LENGTH = "Fragmenty"

DASH = "\N{EN DASH}"
NONE = ["0", "0.0%", DASH]
TOP_NOTE = "Liczba wejść na mównicę, nie czas ani długość; bez prowadzenia obrad."


# --- databases ---


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """Empty tables; rolled back after each test."""
    with psycopg.connect(database_url) as conn:
        yield conn
        conn.rollback()


@pytest.fixture
def cli_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A migrated database of its own, given to main() through the environment."""
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        monkeypatch.setenv("SEJM_DATABASE_URL", url)
        monkeypatch.setenv("SEJM_TERM", "10")
        yield url


# --- rows ---


def add_day(conn: Conn, sitting: int, *days: date, term: int = 10) -> None:
    """A sitting (when it is not there yet) and its days."""
    conn.execute(
        "INSERT INTO sitting (term, number, title) VALUES (%s, %s, 'Posiedzenie') ON CONFLICT DO NOTHING",
        (term, sitting),
    )
    for day in days:
        conn.execute(
            "INSERT INTO sitting_day (term, sitting, day) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (term, sitting, day),
        )


def add_mp(conn: Conn, mp_id: int, name: str, *, term: int = 10) -> None:
    first, _, last = name.partition(" ")
    conn.execute(
        "INSERT INTO mp (term, id, first_name, last_name, full_name, active)"
        " VALUES (%s, %s, %s, %s, %s, true)",
        (term, mp_id, first, last, name),
    )


def add_membership(conn: Conn, mp_id: int, since: date, until: date | None = None, *, term: int = 10) -> None:
    conn.execute("INSERT INTO club (term, id) VALUES (%s, 'A') ON CONFLICT DO NOTHING", (term,))
    conn.execute(
        "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source)"
        " VALUES (%s, %s, 'A', daterange(%s::date, %s::date), 'votes')",
        (term, mp_id, since, until),
    )


def add_statement(
    conn: Conn,
    num: int,
    *segments: tuple[str, list[str]],
    term: int = 10,
    sitting: int = 1,
    day: date = DAY,
    mp_id: int | None = None,
    label: str = MINISTER,
    name: str | None = "Jan Kos",
    unspoken: bool = False,
    started_at: datetime | None = START,
    ended_at: datetime | None = END,
) -> None:
    """A statement with exactly the given segments (label, paragraphs); its sitting and day are created."""
    add_day(conn, sitting, day, term=term)
    conn.execute(
        "INSERT INTO statement (term, sitting, day, num, speaker_label, speaker_name, mp_id, unspoken,"
        " started_at, ended_at, source_url) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'https://x.test')",
        (term, sitting, day, num, label, name, mp_id, unspoken, started_at, ended_at),
    )
    for seq, (segment_label, paragraphs) in enumerate(segments):
        conn.execute(
            "INSERT INTO statement_segment (term, sitting, day, num, seq, speaker_label, paragraphs)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (term, sitting, day, num, seq, segment_label, paragraphs),
        )


def text(length: int) -> tuple[str, list[str]]:
    """One segment with one paragraph of that many characters (two bytes each in UTF-8)."""
    return (MINISTER, ["ż" * length])


def add_chunk(
    conn: Conn,
    num: int,
    length: int,
    *,
    seq: int = 0,
    idx: int = 0,
    term: int = 10,
    sitting: int = 1,
    day: date = DAY,
) -> None:
    """char_end - char_start is not the length: a chunk is measured by its text."""
    conn.execute(
        "INSERT INTO chunk (term, sitting, day, num, seq, idx, speaker_label, char_start, char_end, text)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 7777, %s)",
        (term, sitting, day, num, seq, idx, MINISTER, "ż" * length),
    )


def add_voting(
    conn: Conn, number: int, *votes: str, kind: str = "ELECTRONIC", term: int = 10, sitting: int = 1
) -> None:
    """A voting and one vote of each of the MPs 1, 2, 3..., which must exist."""
    add_day(conn, sitting, term=term)
    conn.execute("INSERT INTO club (term, id) VALUES (%s, 'A') ON CONFLICT DO NOTHING", (term,))
    conn.execute(
        "INSERT INTO voting (term, sitting, voting_number, voted_at, title, kind)"
        " VALUES (%s, %s, %s, %s, 'Głosowanie', %s)",
        (term, sitting, number, START, kind),
    )
    for mp_id, vote in enumerate(votes, start=1):
        conn.execute(
            "INSERT INTO vote (term, sitting, voting_number, mp_id, club_id, vote)"
            " VALUES (%s, %s, %s, %s, 'A', %s)",
            (term, sitting, number, mp_id, vote),
        )


def add_print(conn: Conn, number: str, *, term: int = 10) -> None:
    conn.execute("INSERT INTO print (term, number, title) VALUES (%s, %s, 'Druk')", (term, number))


# --- reading the report ---


@dataclass(frozen=True)
class Table:
    header: list[str]
    rows: list[list[str]]

    def row(self, name: str) -> list[str]:
        """Cells after the first one, of the only row with that first cell."""
        found = [r[1:] for r in self.rows if r[0] == name]
        assert len(found) == 1, f"{name!r}: {len(found)} rows in {self.rows}"
        return found[0]


def cells(line: str) -> list[str]:
    """Cells of one row: split on `|`, but not on an escaped one."""
    assert line.startswith("|"), f"not a table row: {line!r}"
    assert re.search(r"(?<!\\)\|$", line), f"not a table row: {line!r}"
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)[1:-1]]


def parse(markdown: str) -> dict[str, Table]:
    """The table under each heading. Every other non-empty line, except the note, must be a complete row."""
    assert "\r" not in markdown  # also a line break in Markdown
    lines: dict[str, list[list[str]]] = {}
    title = None
    for line in markdown.split("\n"):
        if line.startswith("#"):
            title = line.lstrip("#").strip()
            assert title not in lines, f"two headings {title!r}"
            lines[title] = []
        elif line == TOP_NOTE:
            assert title == TOP
        elif line.strip():
            assert title is not None, f"text before the first heading: {line!r}"
            lines[title].append(cells(line))
    tables: dict[str, Table] = {}
    for title, (header, separator, *rows) in lines.items():
        assert all(re.fullmatch(r":?-{3,}:?", c) for c in separator), f"{title}: {separator}"
        for row in (separator, *rows):
            assert len(row) == len(header), f"{title}: {row}"
        tables[title] = Table(header, rows)
    return tables


def tables_of(conn: Conn, term: int = 10) -> dict[str, Table]:
    return parse(build_report(conn, term))


def odd(conn: Conn, name: str) -> list[str]:
    """[count, share, example] of one row of "Braki i dziwne rekordy"."""
    return tables_of(conn)[ODD].row(name)


# --- the whole text ---


def tiny_database(conn: Conn) -> None:
    add_mp(conn, 1, "Anna Nowak")
    add_mp(conn, 2, "Piotr Zieliński")
    add_membership(conn, 1, date(2023, 11, 13))
    anna = "Poseł Anna Nowak"
    add_statement(
        conn,
        1,
        (anna, ["a" * 60, "b" * 39]),
        ("Marszałek", ["c" * 20]),
        (anna, ["d" * 8]),
        mp_id=1,
        label=anna,
        name="Anna Nowak",
    )
    add_statement(conn, 2, text(40), ended_at=None)
    add_statement(conn, 3, text(200), mp_id=2, unspoken=True, started_at=None, ended_at=None)
    add_day(conn, 2, date(2026, 12, 2))
    add_chunk(conn, 1, 100)
    add_chunk(conn, 2, 40)
    add_chunk(conn, 3, 200)
    add_voting(conn, 1, "YES", "NO")
    add_voting(conn, 2, "YES")
    add_voting(conn, 3, kind="ON_LIST")
    add_print(conn, "3138")


TINY_REPORT = f"""\
## Zakres

| Co | Liczba |
|---|---|
| Posiedzenia na liście | 2 |
| Posiedzenia z wypowiedziami | 1 |
| Dni z wypowiedziami | 1 |
| Pierwszy dzień z wypowiedziami | 2026-11-18 |
| Ostatni dzień z wypowiedziami | 2026-11-18 |
| Wypowiedzi | 3 |
| Wygłoszone | 2 |
| Niewygłoszone | 1 |
| Fragmenty | 3 |
| Głosowania | 3 |
| Zapisy głosów (z nieobecnymi) | 3 |
| Druki (z dodatkowymi) | 1 |
| Posłowie na liście (także z wygasłym mandatem) | 2 |

## Mówcy

| Co | Liczba |
|---|---|
| Osoby z listy posłów z wypowiedzią | 2 |
| Osoby z listy posłów z wypowiedzią wygłoszoną | 1 |
| Mówcy bez identyfikatora posła w API | 1 |
| Wypowiedzi mówców bez identyfikatora posła | 1 |

### Najczęściej zabierający głos

| Mówca | Wypowiedzi wygłoszone |
|---|---|
| Anna Nowak | 1 |
| Jan Kos | 1 |

{TOP_NOTE}

## Długość

| Co | Liczba | Min | P10 | Mediana | P90 | P99 | Maks |
|---|---|---|---|---|---|---|---|
| Wypowiedzi wygłoszone | 2 | 40 | 40 | 40 | 130 | 130 | 130 |
| Wypowiedzi niewygłoszone | 1 | 200 | 200 | 200 | 200 | 200 | 200 |
| Fragmenty | 3 | 40 | 40 | 100 | 200 | 200 | 200 |

## Braki i dziwne rekordy

| Co | Liczba | Udział | Przykład |
|---|---|---|---|
| Puste wypowiedzi | 0 | 0.0% | {DASH} |
| Krótkie wypowiedzi | 1 | 33.3% | 1/2026-11-18/2 |
| Bez godziny rozpoczęcia | 0 | 0.0% | {DASH} |
| Bez godziny zakończenia | 1 | 50.0% | 1/2026-11-18/2 |
| Wypowiedzi osób z listy posłów bez znanego klubu w tym dniu | 1 | 50.0% | 1/2026-11-18/3 |
| Wypowiedzi z więcej niż jednym mówcą (zwykle wejście marszałka) | 1 | 33.3% | 1/2026-11-18/1 |
| Krótkie fragmenty | 1 | 33.3% | 1/2026-11-18/2/0/0 |
| Posiedzenia bez wczytanych wypowiedzi (także przyszłe) | 1 | 50.0% | 2 |
| Wczytane dni bez żadnej wypowiedzi | 1 | 50.0% | 2/2026-12-02 |

## Głosowania

| Rodzaj | Liczba |
|---|---|
| ELECTRONIC | 2 |
| ON_LIST | 1 |

### Zapisy głosów

| Głos | Liczba | Udział w zapisach |
|---|---|---|
| YES | 2 | 66.7% |
| NO | 1 | 33.3% |
"""


def test_exact_text_for_a_tiny_database(db: Conn) -> None:
    tiny_database(db)
    assert build_report(db, 10) == TINY_REPORT


def test_sections_headers_and_rows_are_always_there_in_the_same_order(db: Conn) -> None:
    add_statement(db, 1, text(100))

    report_text = build_report(db, 10)

    assert re.findall(r"^#+ .*$", report_text, re.MULTILINE) == [
        f"## {SCOPE}",
        f"## {SPEAKERS}",
        f"### {TOP}",
        f"## {LENGTH}",
        f"## {ODD}",
        f"## {VOTINGS}",
        f"### {VOTES}",
    ]
    tables = parse(report_text)
    assert [r[0] for r in tables[ODD].rows] == [
        EMPTY,
        SHORT,
        NO_START,
        NO_END,
        NO_CLUB,
        MANY_SPEAKERS,
        SHORT_CHUNKS,
        SILENT_SITTINGS,
        SILENT_DAYS,
    ]
    assert [r[0] for r in tables[LENGTH].rows] == [SPOKEN_LENGTH, UNSPOKEN_LENGTH, CHUNK_LENGTH]
    assert tables[VOTINGS] == Table(["Rodzaj", "Liczba"], [])
    assert tables[VOTES] == Table(["Głos", "Liczba", "Udział w zapisach"], [])


def test_other_terms_are_never_counted(db: Conn) -> None:
    """Term 9 has the same sitting, day, statement and MP numbers with other content, and more of them."""
    tiny_database(db)
    add_day(db, 3, date(2026, 12, 9))

    add_mp(db, 1, "Ewa Inna", term=9)
    add_mp(db, 2, "Olga Inna", term=9)
    add_mp(db, 3, "Adam Inny", term=9)
    add_membership(db, 2, date(2019, 11, 12), term=9)  # MP 2 of term 10 has no club
    two_speakers = (("Marszałek", ["m"]), (MINISTER, ["x" * 9000]))
    add_statement(db, 1, term=9, mp_id=1)
    add_statement(db, 2, *two_speakers, term=9, mp_id=2)
    add_statement(db, 3, *two_speakers, term=9, started_at=None, ended_at=None)
    add_statement(db, 1, text(1), term=9, day=date(2019, 11, 12))
    add_statement(db, 1, text(1), term=9, sitting=2, day=date(2026, 12, 2), name="Inny Gość")
    add_statement(db, 1, text(1), term=9, sitting=3, day=date(2027, 1, 5), unspoken=True)
    add_day(db, 3, date(2026, 12, 9), term=9)
    add_statement(db, 2, text(1), term=9, sitting=3, day=date(2026, 12, 9))
    add_day(db, 4, date(2027, 1, 6), term=9)
    for num in (1, 2, 3):
        add_chunk(db, num, 1, term=9)
        add_chunk(db, num, 9000, term=9, idx=1)
    add_voting(db, 1, "ABSENT", "ABSENT", "ABSENT", term=9)
    add_voting(db, 7, "NO", kind="TRADITIONAL", term=9)
    add_print(db, "3138", term=9)
    add_print(db, "9", term=9)
    with_term_9 = build_report(db, 10)

    db.rollback()
    tiny_database(db)
    add_day(db, 3, date(2026, 12, 9))
    assert with_term_9 == build_report(db, 10)


def test_term_is_the_argument(db: Conn) -> None:
    add_statement(db, 1, text(100))
    add_statement(db, 1, text(100), term=9)
    add_statement(db, 2, text(100), term=9)

    assert tables_of(db, 10)[SCOPE].row("Wypowiedzi") == ["1"]
    assert tables_of(db, 9)[SCOPE].row("Wypowiedzi") == ["2"]


def test_term_without_any_data_has_zeros_and_dashes(db: Conn) -> None:
    tables = tables_of(db)

    dates = {"Pierwszy dzień z wypowiedziami", "Ostatni dzień z wypowiedziami"}
    assert all(r[1] == (DASH if r[0] in dates else "0") for r in tables[SCOPE].rows)
    assert all(r[1] == "0" for r in tables[SPEAKERS].rows)
    assert tables[TOP].rows == []
    assert all(r[1:] == ["0", *[DASH] * 6] for r in tables[LENGTH].rows)
    assert len(tables[ODD].rows) == 9
    assert all(r[1:] == NONE for r in tables[ODD].rows)


def insert_ties(conn: Conn, *, backwards: bool) -> None:
    """The same rows, written in either order."""
    step = -1 if backwards else 1
    names = ["Anna Nowak", "Jan Kowalski", "Jan Kowalski"]
    for mp_id, name in list(enumerate(names, start=1))[::step]:
        add_mp(conn, mp_id, name)
    for sitting in (1, 2)[::step]:
        add_day(conn, sitting + 2, date(2026, 12, sitting))
        for num in range(1, 13)[::step]:
            add_statement(conn, num, sitting=sitting, name=f"Gość {num:02d}", ended_at=None)
            add_chunk(conn, num, 10, sitting=sitting)
        for num, mp_id in [(13, 1), (14, 2), (15, 3)][::step]:
            add_statement(conn, num, ("A", ["x"]), ("B", ["y"]), sitting=sitting, mp_id=mp_id)
    kinds = ["ELECTRONIC", "TRADITIONAL"]
    votes = [("YES", "NO", "ABSENT"), ("NO", "ABSENT", "YES")]
    for number in (1, 2)[::step]:
        add_voting(conn, number, *votes[number - 1], kind=kinds[number - 1])


def test_same_data_gives_the_same_text(db: Conn) -> None:
    insert_ties(db, backwards=False)
    first = build_report(db, 10)
    assert build_report(db, 10) == first

    db.rollback()
    insert_ties(db, backwards=True)
    assert build_report(db, 10) == first


def test_large_numbers_have_no_thousands_separators(db: Conn) -> None:
    add_statement(db, 1, text(12345))
    db.execute(
        "INSERT INTO print (term, number, title) SELECT 10, n::text, 'Druk' FROM generate_series(1, 1234) n"
    )

    tables = tables_of(db)

    assert tables[LENGTH].row(SPOKEN_LENGTH) == ["1", *["12345"] * 6]
    assert tables[SCOPE].row("Druki (z dodatkowymi)") == ["1234"]


@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\r"])
def test_pipes_and_line_breaks_in_values_do_not_break_the_tables(db: Conn, line_break: str) -> None:
    dirty = f"Jan | Kowalski{line_break}Nowak"
    add_mp(db, 1, f"MP {dirty}")
    add_statement(db, 1, text(100), mp_id=1)
    add_statement(db, 2, text(100), name=f"Name {dirty}")
    add_statement(db, 3, text(100), name=None, label=f"Label {dirty}")
    add_voting(db, 1, f"Vote {dirty}", kind=f"Kind {dirty}")

    tables = tables_of(db)  # parse() checks that every row is one line with the right number of cells

    top = sorted(tables[TOP].rows)
    assert [r[1] for r in top] == ["1", "1", "1"]
    values = [top[1][0], top[2][0], top[0][0], tables[VOTES].rows[0][0], tables[VOTINGS].rows[0][0]]
    for prefix, value in zip(["MP", "Name", "Label", "Vote", "Kind"], values, strict=True):
        assert re.fullmatch(rf"{prefix} Jan.+Kowalski.+Nowak", value), value
    assert tables[VOTES].rows[0][1:] == ["1", "100.0%"]
    assert tables[VOTINGS].rows[0][1:] == ["1"]


# --- Zakres ---


def test_scope_counts_rows_and_the_days_with_statements(db: Conn) -> None:
    add_day(db, 1, date(2026, 11, 17))  # earlier and later days without statements
    add_statement(db, 1, text(100))
    add_statement(db, 2, text(100), unspoken=True)
    add_statement(db, 1, text(100), day=NEXT_DAY)
    add_statement(db, 1, text(100), sitting=2, day=date(2026, 12, 2))
    add_day(db, 3, date(2026, 12, 16))
    add_mp(db, 1, "Anna Nowak")

    scope = tables_of(db)[SCOPE]

    assert scope.rows == [
        ["Posiedzenia na liście", "3"],
        ["Posiedzenia z wypowiedziami", "2"],
        ["Dni z wypowiedziami", "3"],
        ["Pierwszy dzień z wypowiedziami", "2026-11-18"],
        ["Ostatni dzień z wypowiedziami", "2026-12-02"],
        ["Wypowiedzi", "4"],
        ["Wygłoszone", "3"],
        ["Niewygłoszone", "1"],
        ["Fragmenty", "0"],
        ["Głosowania", "0"],
        ["Zapisy głosów (z nieobecnymi)", "0"],
        ["Druki (z dodatkowymi)", "0"],
        ["Posłowie na liście (także z wygasłym mandatem)", "1"],
    ]


def test_a_date_shared_by_two_sittings_is_two_days(db: Conn) -> None:
    add_statement(db, 1, text(100), sitting=1)
    add_statement(db, 1, text(100), sitting=2)

    assert tables_of(db)[SCOPE].row("Dni z wypowiedziami") == ["2"]


# --- Mówcy ---


def test_speakers_are_counted_once_and_mps_apart_from_others(db: Conn) -> None:
    for mp_id, name in enumerate(["Anna Nowak", "Piotr Zieliński", "Ewa Milcząca"], start=1):
        add_mp(db, mp_id, name)
    add_statement(db, 1, text(100), mp_id=1)
    add_statement(db, 2, text(100), mp_id=1)
    add_statement(db, 3, text(100), mp_id=2, unspoken=True)
    add_statement(db, 4, text(100), name="Jan Kos", label="Minister Jan Kos")
    add_statement(db, 5, text(100), name="Jan Kos", label="Prezes Jan Kos", unspoken=True)
    add_statement(db, 6, text(100), name=None, label="Głos z sali")
    add_statement(db, 7, text(100), name=None, label="Marszałek Senior")

    assert tables_of(db)[SPEAKERS].rows == [
        ["Osoby z listy posłów z wypowiedzią", "2"],
        ["Osoby z listy posłów z wypowiedzią wygłoszoną", "1"],
        ["Mówcy bez identyfikatora posła w API", "3"],
        ["Wypowiedzi mówców bez identyfikatora posła", "4"],
    ]


def test_two_mps_with_the_same_name_are_two_speakers(db: Conn) -> None:
    """And a guest of that name is a third one."""
    add_mp(db, 1, "Jan Kowalski")
    add_mp(db, 2, "Jan Kowalski")
    for num, mp_id in enumerate([1, 1, 1, 2, 2, None], start=1):
        add_statement(db, num, text(100), mp_id=mp_id, name="Jan Kowalski")

    tables = tables_of(db)

    assert tables[SPEAKERS].row("Osoby z listy posłów z wypowiedzią") == ["2"]
    assert tables[SPEAKERS].row("Osoby z listy posłów z wypowiedzią wygłoszoną") == ["2"]
    assert tables[TOP].rows == [["Jan Kowalski", "3"], ["Jan Kowalski", "2"], ["Jan Kowalski", "1"]]


def test_top_speakers_use_the_name_from_the_mp_list_and_the_label_when_there_is_no_name(db: Conn) -> None:
    add_mp(db, 1, "Anna Nowak-Kos")
    add_statement(db, 1, text(100), mp_id=1, name="Anna Nowak")
    add_statement(db, 2, text(100), mp_id=1, name=None)
    add_statement(db, 3, text(100), name=None, label="Głos z sali")

    assert tables_of(db)[TOP].rows == [["Anna Nowak-Kos", "2"], ["Głos z sali", "1"]]


def test_top_speakers_are_ten_with_ties_by_name(db: Conn) -> None:
    names = [f"Mówca {n:02d}" for n in range(1, 13)]
    for num, name in enumerate([*reversed(names), "Mówca 12", "Mówca 07"], start=1):
        add_statement(db, num, text(100), name=name)

    assert tables_of(db)[TOP].rows == [
        ["Mówca 07", "2"],
        ["Mówca 12", "2"],
        *[[f"Mówca {n:02d}", "1"] for n in (1, 2, 3, 4, 5, 6, 8, 9)],
    ]


def test_ties_do_not_depend_on_the_locale_of_the_server(db: Conn) -> None:
    for num, name in enumerate(["Żaneta", "Łucja", "Zofia", "adam", "Lena"], start=1):
        add_statement(db, num, text(100), name=name)

    assert [r[0] for r in tables_of(db)[TOP].rows] == ["Lena", "Zofia", "adam", "Łucja", "Żaneta"]


def test_top_speakers_are_ordered_by_number_not_by_text(db: Conn) -> None:
    for num in range(1, 11):
        add_statement(db, num, text(100), name="Z Dziesięć")
    for num in range(11, 20):
        add_statement(db, num, text(100), name="A Dziewięć")

    assert tables_of(db)[TOP].rows == [["Z Dziesięć", "10"], ["A Dziewięć", "9"]]


def test_unspoken_texts_do_not_count_in_the_top_speakers(db: Conn) -> None:
    add_statement(db, 1, text(100), name="Mówi Raz")
    for num in (2, 3):
        add_statement(db, num, text(100), name="Mówi Raz", unspoken=True)
    for num in (4, 5, 6):
        add_statement(db, num, text(100), name="Tylko Pisze", unspoken=True)

    assert tables_of(db)[TOP].rows == [["Mówi Raz", "1"]]


# --- Długość ---


def test_statement_length_is_all_paragraphs_of_all_segments_joined_with_newlines(db: Conn) -> None:
    add_statement(db, 1, (MINISTER, ["ż" * 10, "b" * 20]), ("Marszałek", ["c" * 5]), (MINISTER, ["d" * 7]))
    db.execute(
        "UPDATE statement_segment SET interjections = %s",
        (Jsonb([{"speaker": None, "text": "Oklaski", "paragraph": 0}]),),
    )

    assert tables_of(db)[LENGTH].row(SPOKEN_LENGTH) == ["1", *["45"] * 6]  # 42 letters, 3 line breaks


def test_statement_without_segments_has_length_0(db: Conn) -> None:
    add_statement(db, 1)
    add_statement(db, 2, text(100))

    assert tables_of(db)[LENGTH].row(SPOKEN_LENGTH) == ["2", "0", "0", "0", "100", "100", "100"]


def test_segment_without_paragraphs_adds_no_length(db: Conn) -> None:
    add_statement(db, 1, (MINISTER, []), (MINISTER, ["ż" * 10]), (MINISTER, []))

    assert tables_of(db)[LENGTH].row(SPOKEN_LENGTH) == ["1", *["10"] * 6]


def test_percentiles_are_values_from_the_data(db: Conn) -> None:
    """percentile_disc: no interpolation, so the median of 1..100 is 50 and not 50.5."""
    for n in range(1, 101):
        add_statement(db, n, text(n))
        add_chunk(db, n, n * 2)
        add_statement(db, 100 + n, text(n * 3), unspoken=True)

    length = tables_of(db)[LENGTH]

    assert length.header == ["Co", "Liczba", "Min", "P10", "Mediana", "P90", "P99", "Maks"]
    assert length.row(SPOKEN_LENGTH) == ["100", "1", "10", "50", "90", "99", "100"]
    assert length.row(UNSPOKEN_LENGTH) == ["100", "3", "30", "150", "270", "297", "300"]
    assert length.row(CHUNK_LENGTH) == ["100", "2", "20", "100", "180", "198", "200"]


def test_length_of_nothing_is_a_dash(db: Conn) -> None:
    add_statement(db, 1, text(100))

    length = tables_of(db)[LENGTH]

    assert length.row(UNSPOKEN_LENGTH) == ["0", *[DASH] * 6]
    assert length.row(CHUNK_LENGTH) == ["0", *[DASH] * 6]


# --- Braki i dziwne rekordy ---


def test_empty_and_short_statements(db: Conn) -> None:
    """Empty is not short; 49 characters are short and 50 are not. Unspoken texts count too."""
    add_statement(db, 1, text(50))
    add_statement(db, 2, text(49))
    add_statement(db, 3, text(1), unspoken=True)
    add_statement(db, 4)
    add_statement(db, 5, (MINISTER, []))
    add_statement(db, 6, (MINISTER, [""]), unspoken=True)
    add_statement(db, 7, (MINISTER, ["x" * 25]), (MINISTER, ["x" * 24]))  # 50 with the line break

    assert odd(db, EMPTY) == ["3", "42.9%", "1/2026-11-18/4"]
    assert odd(db, SHORT) == ["2", "28.6%", "1/2026-11-18/2"]


def test_missing_times_count_only_spoken_statements(db: Conn) -> None:
    add_statement(db, 1, text(100), unspoken=True, started_at=None, ended_at=None)
    add_statement(db, 2, text(100), started_at=None)
    add_statement(db, 3, text(100), ended_at=None)
    add_statement(db, 4, text(100), ended_at=None)
    add_statement(db, 5, text(100), unspoken=True)

    assert odd(db, NO_START) == ["1", "33.3%", "1/2026-11-18/2"]
    assert odd(db, NO_END) == ["2", "66.7%", "1/2026-11-18/3"]


def test_mps_without_a_club_on_the_day_of_the_statement(db: Conn) -> None:
    """The base is statements of MPs, also unspoken ones; [since, until) is checked on that day."""
    for mp_id, name in enumerate(["Anna Nowak", "Piotr Zieliński", "Ewa Bezklubowa"], start=1):
        add_mp(db, mp_id, name)
    add_membership(db, 1, DAY, NEXT_DAY)
    add_membership(db, 2, NEXT_DAY)
    add_statement(db, 1, text(100))  # a guest has no club and is not in the base
    add_statement(db, 2, text(100), mp_id=1)
    add_statement(db, 3, text(100), mp_id=2)  # joins a day later
    add_statement(db, 4, text(100), mp_id=3, unspoken=True)
    add_statement(db, 1, text(100), day=NEXT_DAY, mp_id=1)  # left that day
    add_statement(db, 2, text(100), day=NEXT_DAY, mp_id=2)
    add_statement(db, 3, text(100), day=NEXT_DAY, mp_id=2)

    assert odd(db, NO_CLUB) == ["3", "50.0%", "1/2026-11-18/3"]


def test_statements_with_more_than_one_speaker(db: Conn) -> None:
    add_statement(db, 1, text(60), text(60))  # two segments of one speaker
    add_statement(db, 2, ("Sekretarz Stanu Jan Kos", ["a"]), ("Sekretarz stanu Jan Kos", ["b"]))
    add_statement(db, 3, ("Marszałek", ["a"]))  # not the speaker of the statement, but only one
    add_statement(db, 4)
    add_statement(db, 5, (MINISTER, ["a"]), ("Marszałek", ["b"]), (MINISTER, ["c"]), ("Poseł X", ["d"]))
    add_statement(db, 6, (MINISTER, ["a"]), ("Marszałek", ["b"]), unspoken=True)

    assert odd(db, MANY_SPEAKERS) == ["2", "33.3%", "1/2026-11-18/5"]


def test_short_chunks_have_chunks_as_the_base(db: Conn) -> None:
    add_statement(db, 1, text(100))
    add_statement(db, 2, text(100))
    add_chunk(db, 1, 50)
    add_chunk(db, 2, 50)
    add_chunk(db, 2, 49, seq=1)
    add_chunk(db, 2, 1, seq=1, idx=1)
    add_chunk(db, 2, 300, seq=2)
    add_chunk(db, 2, 300, seq=3)
    add_chunk(db, 2, 300, seq=4)

    assert odd(db, SHORT_CHUNKS) == ["2", "28.6%", "1/2026-11-18/2/1/0"]


def test_sittings_and_days_without_statements(db: Conn) -> None:
    add_statement(db, 1, text(100))
    add_statement(db, 2, text(100))
    add_day(db, 1, NEXT_DAY)
    add_day(db, 2)  # no days yet
    add_day(db, 3, NEXT_DAY, date(2026, 11, 20))

    assert odd(db, SILENT_SITTINGS) == ["2", "66.7%", "2"]
    assert odd(db, SILENT_DAYS) == ["3", "75.0%", "1/2026-11-19"]


def test_day_of_another_sitting_with_the_same_date_is_without_statements(db: Conn) -> None:
    add_statement(db, 1, text(100), sitting=1)
    add_day(db, 2, DAY)

    assert odd(db, SILENT_DAYS) == ["1", "50.0%", "2/2026-11-18"]


@pytest.mark.parametrize(("statements", "share"), [(2000, "0.1%"), (2001, "<0.1%")])
def test_a_small_share_is_not_shown_as_zero(db: Conn, statements: int, share: str) -> None:
    add_day(db, 1, DAY)
    db.execute(
        "INSERT INTO statement (term, sitting, day, num, speaker_label, source_url, started_at, ended_at)"
        " SELECT 10, 1, %s, n, 'Minister', 'https://x.test', CASE WHEN n > 1 THEN now() END, now()"
        " FROM generate_series(1, %s) n",
        (DAY, statements),
    )
    assert odd(db, NO_START) == ["1", share, "1/2026-11-18/1"]


def test_nothing_odd_is_zero_with_a_dash_also_when_the_base_is_0(db: Conn) -> None:
    """Only one unspoken statement of a guest: no spoken ones, no MPs and no chunks to divide by."""
    add_statement(db, 1, text(100), unspoken=True, started_at=None, ended_at=None)

    rows = tables_of(db)[ODD].rows

    assert len(rows) == 9
    assert all(r[1:] == NONE for r in rows), rows


def test_everything_odd_is_100_percent(db: Conn) -> None:
    add_statement(db, 1, started_at=None, ended_at=None)

    for name in (EMPTY, NO_START, NO_END):
        assert odd(db, name) == ["1", "100.0%", "1/2026-11-18/1"]


def test_the_example_is_the_earliest_statement_in_numeric_order(db: Conn) -> None:
    add_mp(db, 1, "Ewa Bezklubowa")
    for num in (10, 9):
        add_statement(db, num, day=NEXT_DAY, started_at=None, ended_at=None, mp_id=1)
        add_statement(db, num + 10, ("A", ["a"]), ("B", ["b"]), day=NEXT_DAY)
    first = "1/2026-11-19/9"
    assert [odd(db, name)[2] for name in (EMPTY, NO_START, NO_END, NO_CLUB)] == [first] * 4
    assert [odd(db, name)[2] for name in (SHORT, MANY_SPEAKERS)] == ["1/2026-11-19/19"] * 2

    # An earlier day wins over a lower number.
    add_statement(db, 30, started_at=None, ended_at=None, mp_id=1)
    add_statement(db, 31, ("A", ["a"]), ("B", ["b"]))
    first = "1/2026-11-18/30"
    assert [odd(db, name)[2] for name in (EMPTY, NO_START, NO_END, NO_CLUB)] == [first] * 4
    assert [odd(db, name)[2] for name in (SHORT, MANY_SPEAKERS)] == ["1/2026-11-18/31"] * 2


def test_the_example_is_from_sitting_9_before_10(db: Conn) -> None:
    add_mp(db, 1, "Ewa Bezklubowa")
    for sitting, day in [(10, NEXT_DAY), (9, DAY)]:
        add_statement(db, 5, sitting=sitting, day=day, started_at=None, ended_at=None, mp_id=1)
        add_statement(db, 6, ("A", ["a"]), ("B", ["b"]), sitting=sitting, day=day)
        add_chunk(db, 6, 10, sitting=sitting, day=day)
    for name in (EMPTY, NO_START, NO_END, NO_CLUB):
        assert odd(db, name)[2] == "9/2026-11-18/5"
    for name in (SHORT, MANY_SPEAKERS):
        assert odd(db, name)[2] == "9/2026-11-18/6"
    assert odd(db, SHORT_CHUNKS)[2] == "9/2026-11-18/6/0/0"


def test_the_example_of_silent_sittings_and_days_is_in_numeric_order(db: Conn) -> None:
    add_day(db, 10, date(2026, 12, 2))
    add_day(db, 9, NEXT_DAY, DAY)

    assert odd(db, SILENT_SITTINGS)[2] == "9"
    assert odd(db, SILENT_DAYS)[2] == "9/2026-11-18"


def test_the_example_of_short_chunks_is_in_numeric_order(db: Conn) -> None:
    add_statement(db, 10, text(100))
    add_chunk(db, 10, 10)
    add_statement(db, 9, text(100))
    add_chunk(db, 9, 10, seq=10)
    assert odd(db, SHORT_CHUNKS)[2] == "1/2026-11-18/9/10/0"
    add_chunk(db, 9, 10, seq=9, idx=10)
    assert odd(db, SHORT_CHUNKS)[2] == "1/2026-11-18/9/9/10"
    add_chunk(db, 9, 10, seq=9, idx=9)
    assert odd(db, SHORT_CHUNKS)[2] == "1/2026-11-18/9/9/9"


# --- Głosowania ---


def test_votings_and_votes_by_count_then_by_name(db: Conn) -> None:
    add_statement(db, 1, text(100))
    for mp_id in range(1, 5):
        add_mp(db, mp_id, f"Poseł {mp_id}")
    add_voting(db, 1, "YES", "NO", "PRESENT", "YES", kind="TRADITIONAL")
    add_voting(db, 2, "YES", "NO", "ABSENT", kind="SECRET")
    add_voting(db, 3, kind="ELECTRONIC")
    add_voting(db, 4, kind="ELECTRONIC", sitting=2)
    # The numbers stored in the voting row are not used.
    db.execute("UPDATE voting SET yes = 400, no = 30, total_voted = 430")

    tables = tables_of(db)

    assert tables[SCOPE].row("Głosowania") == ["4"]
    assert tables[SCOPE].row("Zapisy głosów (z nieobecnymi)") == ["7"]
    assert tables[VOTINGS] == Table(
        ["Rodzaj", "Liczba"], [["ELECTRONIC", "2"], ["SECRET", "1"], ["TRADITIONAL", "1"]]
    )
    assert tables[VOTES] == Table(
        ["Głos", "Liczba", "Udział w zapisach"],
        [["YES", "3", "42.9%"], ["NO", "2", "28.6%"], ["ABSENT", "1", "14.3%"], ["PRESENT", "1", "14.3%"]],
    )


# --- read-only ---


def test_build_report_only_reads(database_url: str) -> None:
    """In a read-only transaction any write fails, also a temporary table."""
    with psycopg.connect(database_url) as conn:
        conn.read_only = True
        assert build_report(conn, 10).startswith("## Zakres\n")


def test_build_report_leaves_the_transaction_to_the_caller(db: Conn) -> None:
    tiny_database(db)

    build_report(db, 10)

    assert db.info.transaction_status is TransactionStatus.INTRANS
    db.rollback()
    assert db.execute("SELECT count(*) FROM statement").fetchone() == (0,)


# --- main ---


def commit_tiny_database(url: str) -> None:
    with psycopg.connect(url) as conn:
        tiny_database(conn)


def assert_failed_with_a_message(capsys: pytest.CaptureFixture[str]) -> None:
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip()
    assert "Traceback" not in captured.err


def test_main_prints_the_report_and_exits_0(cli_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    commit_tiny_database(cli_url)

    assert main() == 0
    assert capsys.readouterr().out == TINY_REPORT


def test_main_uses_the_configured_term(
    cli_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_tiny_database(cli_url)
    with psycopg.connect(cli_url) as conn:
        add_statement(conn, 1, text(100), term=9)
    monkeypatch.setenv("SEJM_TERM", "9")

    assert main() == 0
    assert parse(capsys.readouterr().out)[SCOPE].row("Wypowiedzi") == ["1"]


def test_main_session_is_read_only(
    cli_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_tiny_database(cli_url)
    read_only: list[object] = []

    def spy(conn: Conn, term: int) -> str:
        read_only.extend(conn.execute("SHOW transaction_read_only").fetchone() or ())
        return build_report(conn, term)

    monkeypatch.setattr(report, "build_report", spy)

    assert main() == 0
    assert read_only == ["on"]
    assert capsys.readouterr().out == TINY_REPORT


def test_main_reports_one_state_of_the_database(
    cli_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_tiny_database(cli_url)

    def load_in_the_middle(conn: Conn, term: int) -> str:
        conn.execute("SELECT 1 FROM statement")
        with psycopg.connect(cli_url) as other:
            add_statement(other, 99, text(100))
            add_chunk(other, 99, 100)
        return build_report(conn, term)

    monkeypatch.setattr(report, "build_report", load_in_the_middle)

    assert main() == 0
    assert capsys.readouterr().out == TINY_REPORT


def test_main_with_a_missing_database_exits_1(
    cli_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SEJM_DATABASE_URL", make_conninfo(cli_url, dbname="sejm_test_missing"))

    assert main() == 1
    assert_failed_with_a_message(capsys)


def test_main_with_a_database_without_tables_exits_1(
    empty_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SEJM_DATABASE_URL", empty_database_url)

    assert main() == 1
    assert_failed_with_a_message(capsys)


def test_main_without_statements_of_the_term_exits_1(
    cli_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sittings, MPs and votings alone, or statements of another term, are not enough."""
    with psycopg.connect(cli_url) as conn:
        add_mp(conn, 1, "Anna Nowak")
        add_day(conn, 1, DAY)
        add_voting(conn, 1, "YES")
        add_statement(conn, 1, text(100), term=9)

    assert main() == 1
    assert_failed_with_a_message(capsys)


def test_running_the_module_gives_the_report_and_the_exit_code(cli_url: str) -> None:
    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "sejm.db.report"],
            env={**os.environ, "PYTHONUTF8": "1"},
            capture_output=True,
            encoding="utf-8",
            check=False,
        )

    without_data = run()
    assert (without_data.returncode, without_data.stdout) == (1, "")

    commit_tiny_database(cli_url)
    with_data = run()
    assert (with_data.returncode, with_data.stdout) == (0, TINY_REPORT)


# --- make report ---


def make(*args: str) -> str:
    return subprocess.run(["make", *args], cwd=ROOT, capture_output=True, encoding="utf-8", check=True).stdout


def test_make_report_runs_the_module() -> None:
    assert "uv run python -m sejm.db.report\n" in make("--dry-run", "report")


def test_make_report_is_a_phony_target_with_a_description() -> None:
    assert re.search(r"^ +report +\S", make("help"), re.MULTILINE)
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^\.PHONY:.*\breport\b", makefile, re.MULTILINE)
