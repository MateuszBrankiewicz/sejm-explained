"""Search chunks of interpellations and replies, and the view over all chunks. Throw-away database.

Contract under test (migration 005_interpellation_chunk.sql, sejm.db.chunks, sejm.db.load); how one text is
split is tested in tests/search/test_chunks.py, the chunks of statements in tests/db/test_chunks.py:
- table interpellation_chunk (term, num, reply_key, idx, char_start, char_end, text), reply_key NULL = the
  question; UNIQUE NULLS NOT DISTINCT (term, num, reply_key, idx); the CHECKs of chunk; deleted together with
  its interpellation or its reply. Replies are identified by key: their seq can move, the key does not
- view search_source: one row per row of chunk and interpellation_chunk, none lost or doubled. source_id:
    - wypowiedz:{term}/{sitting}/{day}/{num}, kind 'statement': the values of chunk_source, title =
      agenda_title, mp_ids / club_ids = the main speaker or '{}' (the chair, a minister, no known club)
    - interpelacja:{term}/{num}, kind 'interpellation': day = receipt_date, seq 0, not unspoken,
      speaker_label = full names of the authors in order, joined with ", ", mp_ids = the authors in order,
      club_ids = their distinct clubs on receipt_date
    - odpowiedz:{term}/{num}/{key}, kind 'reply': seq 0, not unspoken, day, speaker_label and
      source_url of the reply, title of the interpellation, mp_ids / club_ids always '{}':
      a minister's words are not those of the asking MP
- rebuild_interpellation_chunks(conn, term, *, max_chars=MAX_CHARS, overlap_chars=OVERLAP_CHARS)
  -> ChunkLoad(total, written, deleted), one transaction, the same rules as rebuild_chunks: only differences
  are written, other terms and the chunks of statements are never touched, wrong sizes are a ValueError
  before any work in the database
    - a NULL or blank text has no chunks
    - a reply of at most 100 characters with "załącz" (any case) only points to a PDF: no chunks. The whole
      text counts, not one paragraph. A question is never left out
- load_cache(...) -> CacheLoad(..., interpellation_chunks): rebuilds them after the interpellations are
  loaded, also when interpellations.json is not cached (from the rows in the database)
- main(): the summary line has "N chunks, M interpellation chunks" (the totals)
"""

import json
import re
import shutil
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg import errors
from psycopg.pq import TransactionStatus

from sejm.db.chunks import ChunkLoad, rebuild_chunks, rebuild_interpellation_chunks
from sejm.db.interpellations import load_interpellations
from sejm.db.load import load_cache, load_mps, main
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.jsontypes import JSON
from sejm.search.chunks import MAX_CHARS, OVERLAP_CHARS, split_text

from .conftest import temp_database
from .test_chunks import CHAIR, DAY, SPEAKER, add_chunk, add_statement, long_text, write_cache
from .test_interpellations import insert, interpellation, reply, write_body, write_list
from .test_load import MPS, mp

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
Row = tuple[object, ...]

ASKED = date(2026, 2, 28)
ANSWERED = date(2026, 3, 24)
ANNA, PIOTR, JAN = 23, 332, 1  # full names: Anna Nowak, Piotr Zieliński, Jan Kowalski
MEMBERS = ((JAN, "Jan", "Kowalski"), (ANNA, "Anna", "Nowak"), (PIOTR, "Piotr", "Zieliński"))
PLACEHOLDER = "Treść odpowiedzi znajduje się w załączniku."
ROOT = Path(__file__).parent.parent.parent
RAW_DIR = ROOT / "data" / "raw"


# --- databases ---


def seed(conn: Conn) -> None:
    """Two terms with the same MPs, clubs and sitting."""
    for term in (9, 10):
        conn.execute("INSERT INTO club (term, id) VALUES (%s, 'A'), (%s, 'B')", (term, term))
        for mp_id, first, last in MEMBERS:
            conn.execute(
                "INSERT INTO mp (term, id, first_name, last_name, full_name, active)"
                " VALUES (%s, %s, %s, %s, %s, true)",
                (term, mp_id, first, last, f"{first} {last}"),
            )
        conn.execute("INSERT INTO sitting (term, number, title) VALUES (%s, 69, 'Posiedzenie')", (term,))
        conn.execute("INSERT INTO sitting_day (term, sitting, day) VALUES (%s, 69, %s)", (term, DAY))


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """Seeded; everything is rolled back after the test."""
    with psycopg.connect(database_url) as conn:
        seed(conn)
        yield conn
        conn.rollback()


@pytest.fixture
def empty_db(database_url: str) -> Iterator[Conn]:
    with psycopg.connect(database_url) as conn:
        yield conn
        conn.rollback()


@pytest.fixture
def autocommit_db() -> Iterator[Conn]:
    """A database of its own, in autocommit mode: only a transaction opened by the code under test counts."""
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        with psycopg.connect(url, autocommit=True) as conn:
            seed(conn)
            yield conn


# --- rows written by hand ---


def add_question(
    conn: Conn,
    num: int,
    paragraphs: list[str] | None = None,
    *,
    term: int = 10,
    authors: Sequence[int] = (JAN,),
    day: date = ASKED,
) -> None:
    insert(
        conn,
        "interpellation",
        {
            "term": term,
            "num": num,
            "title": f"Interpelacja {term}/{num}",
            "receipt_date": day,
            "sent_date": date(2026, 3, 5),
            "last_modified": datetime(2026, 4, 1, tzinfo=UTC),
            "recipients": ["minister zdrowia"],
            "paragraphs": paragraphs,
            "source_url": f"https://example.test/{term}/pytanie/{num}",
        },
    )
    # The last author first: the order comes from `position`, not from the order of the rows.
    for position, mp_id in reversed(list(enumerate(authors))):
        insert(
            conn,
            "interpellation_author",
            {"term": term, "num": num, "mp_id": mp_id, "position": position},
        )


def add_reply(
    conn: Conn, num: int, seq: int, key: str | None, paragraphs: list[str] | None = None, *, term: int = 10
) -> None:
    insert(
        conn,
        "interpellation_reply",
        {
            "term": term,
            "num": num,
            "seq": seq,
            "key": key,
            "author": f"Minister {key}",
            "receipt_date": ANSWERED,
            "last_modified": datetime(2026, 3, 25, tzinfo=UTC),
            "prolongation": key is None,
            "only_attachment": False,
            "paragraphs": paragraphs,
            "source_url": None if key is None else f"https://example.test/{term}/odpowiedz/{key}",
        },
    )


def add_ichunk(
    conn: Conn,
    num: int = 1,
    key: str | None = None,
    idx: int = 0,
    *,
    term: int = 10,
    start: int = 0,
    end: int = 7,
) -> None:
    """A row of interpellation_chunk, for the rules of the table and the view alone."""
    insert(
        conn,
        "interpellation_chunk",
        {
            "term": term,
            "num": num,
            "reply_key": key,
            "idx": idx,
            "char_start": start,
            "char_end": end,
            "text": "Dlatego",
        },
    )


def add_club(db: Conn, mp_id: int, club: str, during: str = "[2023-11-13,)", term: int = 10) -> None:
    db.execute(
        "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source)"
        " VALUES (%s, %s, %s, %s::daterange, 'votes')",
        (term, mp_id, club, during),
    )


def set_question(db: Conn, num: int, paragraphs: list[str] | None) -> None:
    db.execute("UPDATE interpellation SET paragraphs = %s WHERE term = 10 AND num = %s", (paragraphs, num))


def set_reply(db: Conn, key: str, paragraphs: list[str] | None, term: int = 10) -> None:
    db.execute(
        "UPDATE interpellation_reply SET paragraphs = %s WHERE term = %s AND key = %s",
        (paragraphs, term, key),
    )


# --- reading back ---


def table(db: Conn, term: int = 10) -> list[Row]:
    return db.execute(
        "SELECT num, reply_key, idx, char_start, char_end, text FROM interpellation_chunk WHERE term = %s"
        " ORDER BY num, reply_key NULLS FIRST, idx",
        (term,),
    ).fetchall()


def keys(db: Conn, term: int = 10) -> list[Row]:
    """(num, reply_key) of every text that has chunks."""
    return list(dict.fromkeys(r[:2] for r in table(db, term)))


def expected(
    db: Conn, term: int = 10, max_chars: int = MAX_CHARS, overlap_chars: int = OVERLAP_CHARS
) -> list[Row]:
    """The rows that split_text gives for the texts stored now, without the placeholder replies."""
    texts = db.execute(
        "SELECT num, key, paragraphs FROM (SELECT num, NULL AS key, paragraphs FROM interpellation"
        " WHERE term = %(term)s UNION ALL SELECT num, key, paragraphs FROM interpellation_reply"
        " WHERE term = %(term)s) t WHERE paragraphs IS NOT NULL ORDER BY num, key NULLS FIRST",
        {"term": term},
    ).fetchall()
    rows: list[Row] = []
    for num, key, paragraphs in texts:
        assert isinstance(paragraphs, list)
        lines = [str(p) for p in paragraphs]  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        whole = "\n".join(lines)
        if key is not None and len(whole) <= 100 and "załącz" in whole.lower():
            continue
        for idx, c in enumerate(split_text(lines, max_chars=max_chars, overlap_chars=overlap_chars)):
            rows.append((num, key, idx, c.start, c.end, c.text))
    return rows


def versions(db: Conn, term: int = 10, relation: str = "interpellation_chunk") -> dict[Row, Row]:
    """Physical identity of each row: an unchanged row that was written again gets a new ctid / xmin."""
    key = "num, reply_key, idx" if relation == "interpellation_chunk" else "num, seq, idx"
    query = f"SELECT {key}, xmin::text, ctid::text FROM {relation} WHERE term = %s"
    return {r[:3]: r[3:] for r in db.execute(query.encode(), (term,)).fetchall()}


def rebuilt(db: Conn, term: int = 10) -> list[Row]:
    rebuild_interpellation_chunks(db, term)
    return table(db, term)


def three_interpellations(db: Conn, term: int = 10) -> None:
    """1: long, with a long and a short reply; 2: short, with a prolongation; 3: no text, but a reply."""
    add_question(db, 1, [long_text("budżet", 60), long_text("szkoła", 60)], term=term)
    add_reply(db, 1, 0, "LONG", [long_text("szpital", 80)], term=term)
    add_reply(db, 1, 1, "SHORT", ["Szanowny Panie Marszałku!", "Nie."], term=term)
    add_question(db, 2, ["Czy?"], term=term)
    add_reply(db, 2, 0, None, term=term)
    add_question(db, 3, None, term=term)
    add_reply(db, 3, 0, "THIRD", ["Tak."], term=term)


# --- migration and table ---


def test_migration_is_the_fifth_file(empty_database_url: str) -> None:
    assert apply_migrations(empty_database_url, MIGRATIONS_DIR)[4:5] == ["005_interpellation_chunk.sql"]


def test_migration_is_added_to_a_database_that_already_has_data(
    empty_database_url: str, tmp_path: Path
) -> None:
    for path in MIGRATIONS_DIR.glob("00[1234]_*.sql"):
        shutil.copy(path, tmp_path)
    assert len(apply_migrations(empty_database_url, tmp_path)) == 4
    with psycopg.connect(empty_database_url) as conn:
        seed(conn)
        add_statement(conn, 1)
        add_chunk(conn, 1)
        three_interpellations(conn)

    assert apply_migrations(empty_database_url, MIGRATIONS_DIR)[:1] == ["005_interpellation_chunk.sql"]

    with psycopg.connect(empty_database_url) as conn:
        assert table(conn) == []
        assert conn.execute("SELECT kind FROM search_source").fetchall() == [("statement",)]


@pytest.mark.parametrize(
    ("relation", "columns"),
    [
        ("interpellation_chunk", "term num reply_key idx char_start char_end text"),
        (
            "search_source",
            "source_id kind term day seq idx speaker_label mp_ids club_ids title text unspoken source_url",
        ),
    ],
)
def test_columns_of_the_table_and_the_view(db: Conn, relation: str, columns: str) -> None:
    found = db.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = %s",
        (relation,),
    ).fetchall()
    assert {r[0] for r in found} == set(columns.split())


def test_chunk_is_unique_by_text_and_idx_also_for_the_question(db: Conn) -> None:
    for term in (9, 10):
        add_question(db, 1, term=term)
        add_reply(db, 1, 0, "AAA111", term=term)
        add_reply(db, 1, 1, "BBB222", term=term)
        for key in (None, "AAA111", "BBB222"):  # the question and each reply count from 0
            add_ichunk(db, 1, key, 0, term=term)
            add_ichunk(db, 1, key, 1, term=term)

    for key in (None, "AAA111"):  # None: without NULLS NOT DISTINCT the question could have two chunks 1
        with pytest.raises(errors.UniqueViolation), db.transaction():
            add_ichunk(db, 1, key, 1, start=3)


@pytest.mark.parametrize("key", [None, "AAA111"], ids=["question", "reply"])
def test_position_of_a_chunk_is_checked(db: Conn, key: str | None) -> None:
    add_question(db, 1)
    add_reply(db, 1, 0, "AAA111")

    for idx, start, end in ((-1, 0, 7), (0, -1, 7), (0, 7, 7), (0, 7, 3)):
        with pytest.raises(errors.CheckViolation), db.transaction():
            add_ichunk(db, 1, key, idx, start=start, end=end)
    add_ichunk(db, 1, key, 0, start=0, end=1)


def test_chunk_needs_its_interpellation_and_its_reply_in_the_same_term(db: Conn) -> None:
    add_question(db, 1, term=9)
    add_reply(db, 1, 0, "AAA111", term=9)
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        add_ichunk(db, 1)

    add_question(db, 1)
    add_ichunk(db, 1)
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        add_ichunk(db, 1, "AAA111")


def test_deleting_an_interpellation_deletes_only_its_chunks(db: Conn) -> None:
    for term, num in ((9, 1), (10, 1), (10, 2)):
        add_question(db, num, term=term)
        add_reply(db, num, 0, f"KEY{num}", term=term)
        add_ichunk(db, num, term=term)
        add_ichunk(db, num, f"KEY{num}", term=term)

    db.execute("DELETE FROM interpellation WHERE term = 10 AND num = 1")

    assert keys(db) == [(2, None), (2, "KEY2")]
    assert keys(db, 9) == [(1, None), (1, "KEY1")]


def test_deleting_a_reply_deletes_only_its_chunks(db: Conn) -> None:
    for term in (9, 10):
        add_question(db, 1, term=term)
        for seq, key in enumerate(("AAA111", "BBB222")):
            add_reply(db, 1, seq, key, term=term)
            add_ichunk(db, 1, key, term=term)
        add_ichunk(db, 1, term=term)

    db.execute("DELETE FROM interpellation_reply WHERE term = 10 AND key = 'AAA111'")

    assert keys(db) == [(1, None), (1, "BBB222")]
    assert keys(db, 9) == [(1, None), (1, "AAA111"), (1, "BBB222")]


# --- view search_source ---


def source(db: Conn, source_id: str) -> list[dict[str, object]]:
    """All columns of the chunks of one source. club_ids has no order in the contract: sorted here."""
    cur = db.execute(
        "SELECT source_id, kind, term, day, seq, idx, speaker_label, mp_ids, CASE WHEN club_ids IS NOT NULL"
        " THEN ARRAY(SELECT unnest(club_ids) ORDER BY 1) END AS club_ids, title, text, unspoken, source_url"
        " FROM search_source WHERE source_id = %s ORDER BY seq, idx",
        (source_id,),
    )
    assert cur.description is not None
    names = [column.name for column in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def people(db: Conn, source_id: str) -> list[Row]:
    return [(r["speaker_label"], r["mp_ids"], r["club_ids"]) for r in source(db, source_id)]


def test_statement_in_the_view(db: Conn) -> None:
    add_club(db, JAN, "A")
    add_statement(db, 5)
    add_chunk(db, 5, seq=2, idx=1, text="Wysoka Izbo!")

    [row] = source(db, "wypowiedz:10/69/2026-11-18/5")

    assert row == {
        "source_id": "wypowiedz:10/69/2026-11-18/5",
        "kind": "statement",
        "term": 10,
        "day": DAY,
        "seq": 2,
        "idx": 1,
        "speaker_label": SPEAKER,
        "mp_ids": [JAN],
        "club_ids": ["A"],
        "title": "Sprawozdanie",
        "text": "Wysoka Izbo!",
        "unspoken": True,
        "source_url": "https://example.test/5",
    }
    db.execute("UPDATE statement SET unspoken = false, agenda_title = NULL")  # outside the agenda
    [row] = source(db, "wypowiedz:10/69/2026-11-18/5")
    assert (row["unspoken"], row["title"]) == (False, None)


def test_the_chair_inside_a_statement_is_not_the_main_speaker(db: Conn) -> None:
    add_club(db, JAN, "A")
    add_statement(db, 5, (SPEAKER, ["Raz."]), (CHAIR, ["Dziękuję."]), (SPEAKER, ["Dwa."]))
    rebuild_chunks(db, 10)

    assert people(db, "wypowiedz:10/69/2026-11-18/5") == [
        (SPEAKER, [JAN], ["A"]),
        (CHAIR, [], []),
        (SPEAKER, [JAN], ["A"]),
    ]


def test_statement_without_an_mp_or_a_club_has_empty_arrays(db: Conn) -> None:
    add_statement(db, 5, mp_id=None)  # a minister from outside the Sejm
    add_chunk(db, 5)
    add_statement(db, 6)  # an MP with no known club on that day
    add_chunk(db, 6)

    assert people(db, "wypowiedz:10/69/2026-11-18/5") == [(SPEAKER, [], [])]
    assert people(db, "wypowiedz:10/69/2026-11-18/6") == [(SPEAKER, [JAN], [])]


def test_question_in_the_view(db: Conn) -> None:
    add_club(db, JAN, "A")
    add_club(db, PIOTR, "B", term=9)
    add_question(db, 7, term=9, authors=[PIOTR])  # the same number in another term
    add_question(db, 7)
    add_reply(db, 7, 0, "AAA111")
    add_ichunk(db, 7, idx=3)
    add_ichunk(db, 7, term=9)

    [row] = source(db, "interpelacja:10/7")

    assert row == {
        "source_id": "interpelacja:10/7",
        "kind": "interpellation",
        "term": 10,
        "day": ASKED,
        "seq": 0,
        "idx": 3,
        "speaker_label": "Jan Kowalski",
        "mp_ids": [JAN],
        "club_ids": ["A"],
        "title": "Interpelacja 10/7",
        "text": "Dlatego",
        "unspoken": False,
        "source_url": "https://example.test/10/pytanie/7",
    }
    assert people(db, "interpelacja:9/7") == [("Piotr Zieliński", [PIOTR], ["B"])]


def test_several_authors_are_in_the_order_of_the_signatures(db: Conn) -> None:
    # Neither by id nor by name; the clubs are distinct.
    add_club(db, ANNA, "B")
    add_club(db, PIOTR, "A")
    add_club(db, JAN, "B")
    add_question(db, 7, authors=[ANNA, PIOTR, JAN])
    add_ichunk(db, 7, idx=0)
    add_ichunk(db, 7, idx=1)

    row = ("Anna Nowak, Piotr Zieliński, Jan Kowalski", [ANNA, PIOTR, JAN], ["A", "B"])
    assert people(db, "interpelacja:10/7") == [row, row]


def test_club_of_an_author_is_the_one_on_the_receipt_day(db: Conn) -> None:
    # Jan leaves A for B on 1 March 2026, between the question and its sent_date (5 March) and reply.
    add_club(db, JAN, "A", "[2023-11-13, 2026-03-01)")
    add_club(db, JAN, "B", "[2026-03-01,)")
    add_question(db, 1, day=date(2026, 2, 28))
    add_question(db, 2, day=date(2026, 3, 1))
    for num in (1, 2):
        add_ichunk(db, num)

    assert people(db, "interpelacja:10/1") == [("Jan Kowalski", [JAN], ["A"])]
    assert people(db, "interpelacja:10/2") == [("Jan Kowalski", [JAN], ["B"])]


def test_author_without_a_known_club_adds_no_club(db: Conn) -> None:
    add_club(db, PIOTR, "A")
    add_question(db, 1, authors=[JAN, PIOTR])
    add_question(db, 2, authors=[JAN])
    for num in (1, 2):
        add_ichunk(db, num)

    assert people(db, "interpelacja:10/1") == [("Jan Kowalski, Piotr Zieliński", [JAN, PIOTR], ["A"])]
    assert people(db, "interpelacja:10/2") == [("Jan Kowalski", [JAN], [])]


def test_question_without_authors_is_not_lost(db: Conn) -> None:
    add_question(db, 1, authors=[])
    add_ichunk(db, 1)

    [row] = source(db, "interpelacja:10/1")

    assert (row["mp_ids"], row["club_ids"]) == ([], [])


def test_reply_in_the_view_is_never_attributed_to_the_asking_mp(db: Conn) -> None:
    add_club(db, JAN, "A")
    for term in (9, 10):  # the same number and key in another term
        add_question(db, 7, term=term)
        add_reply(db, 7, 0, None, term=term)
        add_reply(db, 7, 1, "BBB222", term=term)
        add_reply(db, 7, 2, "AAA111", term=term)
        add_ichunk(db, 7, "AAA111", 3, term=term)

    [row] = source(db, "odpowiedz:10/7/AAA111")

    assert row == {
        "source_id": "odpowiedz:10/7/AAA111",
        "kind": "reply",
        "term": 10,
        "day": ANSWERED,
        "seq": 0,  # not the place of the reply, which can move
        "idx": 3,
        "speaker_label": "Minister AAA111",
        "mp_ids": [],
        "club_ids": [],
        "title": "Interpelacja 10/7",
        "text": "Dlatego",
        "unspoken": False,
        "source_url": "https://example.test/10/odpowiedz/AAA111",
    }


def test_changed_metadata_is_seen_without_a_rebuild(db: Conn) -> None:
    three_interpellations(db)
    rebuild_interpellation_chunks(db, 10)
    before = versions(db)
    db.execute("UPDATE interpellation SET title = 'Nowy tytuł' WHERE num = 1")
    db.execute("UPDATE interpellation_reply SET author = 'Inny minister' WHERE key = 'SHORT'")

    [row] = source(db, "odpowiedz:10/1/SHORT")
    assert (row["title"], row["speaker_label"]) == ("Nowy tytuł", "Inny minister")
    assert rebuild_interpellation_chunks(db, 10).written == 0
    assert versions(db) == before


def test_view_has_exactly_one_row_per_chunk_of_either_table(db: Conn) -> None:
    for term in (9, 10):  # several authors, club periods, replies and segments, the same keys in two terms
        for mp_id in (JAN, ANNA, PIOTR):
            add_club(db, mp_id, "A", "[2019-11-13, 2026-03-01)", term)
            add_club(db, mp_id, "B", "[2026-03-01,)", term)
        segments = [(SPEAKER, [long_text("budżet", 60)]), (CHAIR, ["Dziękuję."]), (SPEAKER, ["Tak."])]
        for num in (1, 2):
            add_statement(db, num, *segments, term=term)
        three_interpellations(db, term)
        add_question(db, 4, [long_text("kolej", 60)], term=term, authors=[ANNA, PIOTR, JAN])
        add_question(db, 5, ["Dlaczego?"], term=term, authors=[])
        rebuild_chunks(db, term)
        rebuild_interpellation_chunks(db, term)

    chunks = db.execute(
        "SELECT 'wypowiedz:' || term || '/' || sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num,"
        " idx, text FROM chunk UNION ALL SELECT CASE WHEN reply_key IS NULL"
        " THEN 'interpelacja:' || term || '/' || num ELSE 'odpowiedz:' || term || '/' || num || '/' ||"
        " reply_key END, idx, text FROM interpellation_chunk ORDER BY 1, 2, 3"
    ).fetchall()
    assert len(chunks) > 40
    assert db.execute("SELECT source_id, idx, text FROM search_source ORDER BY 1, 2, 3").fetchall() == chunks
    distinct = db.execute("SELECT DISTINCT source_id, seq, idx FROM search_source").fetchall()
    assert len(distinct) == len(chunks)


# --- rebuild_interpellation_chunks ---


def test_every_question_and_reply_becomes_its_own_chunks(db: Conn) -> None:
    three_interpellations(db)

    result = rebuild_interpellation_chunks(db, 10)

    rows = table(db)
    assert result == ChunkLoad(total=len(rows), written=len(rows), deleted=0)
    assert rows == expected(db)
    assert keys(db) == [(1, None), (1, "LONG"), (1, "SHORT"), (2, None), (3, "THIRD")]
    assert len([r for r in rows if r[:2] == (1, None)]) > 3  # split with the default size
    assert len([r for r in rows if r[:2] == (1, "LONG")]) > 2
    assert [r[2:] for r in rows if r[1] == "SHORT"] == [(0, 0, 30, "Szanowny Panie Marszałku!\nNie.")]


def test_chunk_is_a_literal_part_of_its_text(db: Conn) -> None:
    three_interpellations(db)
    rebuild_interpellation_chunks(db, 10)

    literal = db.execute(
        "SELECT count(*) FROM interpellation_chunk c JOIN interpellation i USING (term, num)"
        " LEFT JOIN interpellation_reply r ON r.term = c.term AND r.key = c.reply_key"
        " WHERE c.text = substr(array_to_string(CASE WHEN c.reply_key IS NULL THEN i.paragraphs"
        " ELSE r.paragraphs END, E'\\n'), c.char_start + 1, c.char_end - c.char_start)"
    ).fetchone()

    assert literal == (len(table(db)),)


@pytest.mark.parametrize("blank", [None, [], [""], [" ", "\n\t"]], ids=str)
def test_null_or_blank_text_has_no_chunks(db: Conn, blank: list[str] | None) -> None:
    add_question(db, 1, blank)
    add_reply(db, 1, 0, None)  # a prolongation
    add_reply(db, 1, 1, "AAA111", blank)
    add_question(db, 2, ["Czy?"])

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=1, written=1, deleted=0)
    assert keys(db) == [(2, None)]


def test_term_without_interpellations_has_no_chunks(db: Conn) -> None:
    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=0, written=0, deleted=0)


def test_identical_questions_all_have_chunks(db: Conn) -> None:
    for num in (1, 2, 3):  # one question sent to many ministries
        add_question(db, num, ["Czy ministerstwo zna sprawę?"])

    assert rebuild_interpellation_chunks(db, 10).total == 3
    assert keys(db) == [(1, None), (2, None), (3, None)]


# --- replies that only point to a PDF ---

BOUNDARY = "Odpowiedź w załączniku ".ljust(100, "x")


@pytest.mark.parametrize(
    "text",
    [
        [PLACEHOLDER],
        ["Tekst odpowiedzi w załączniku."],
        ["W załączeniu odpowiedź na interpelację."],
        ["Załączam odpowiedź."],
        ["ODPOWIEDŹ W ZAŁĄCZNIKU"],
        ["Odpowiedź:", "w pliku", "zAłĄcZonym"],  # in any paragraph
        [BOUNDARY],
    ],
    ids=str,
)
def test_placeholder_reply_has_no_chunks(db: Conn, text: list[str]) -> None:
    add_question(db, 1, ["Czy?"])
    add_reply(db, 1, 0, "PDF", text)
    add_reply(db, 1, 1, "REAL", ["Tak."])

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=2, written=2, deleted=0)
    assert keys(db) == [(1, None), (1, "REAL")]


@pytest.mark.parametrize(
    "text",
    [
        ["Nie."],
        ["Odpowiedź znajduje się na stronie ministerstwa."],
        ["Łącznie wydano 5 mln zł."],  # not "załącz"
        [BOUNDARY + "x"],
        [PLACEHOLDER, "Ministerstwo nie prowadzi takich prac i nie planuje zmiany przepisów w tym roku."],
        ["Ministerstwo nie prowadzi prac nad zmianą ustawy. " * 3 + "Dane są w załączniku."],
    ],
    ids=["one word", "no attachment", "similar word", "101 characters", "longer as a whole", "real answer"],
)
def test_short_real_answer_is_kept(db: Conn, text: list[str]) -> None:
    add_question(db, 1)
    add_reply(db, 1, 0, "REAL", text)

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=1, written=1, deleted=0)
    assert [r[5] for r in table(db)] == ["\n".join(text)]


def test_boundary_texts_have_100_and_101_characters() -> None:
    assert (len(BOUNDARY), len(BOUNDARY + "x")) == (100, 101)


def test_question_is_never_left_out(db: Conn) -> None:
    add_question(db, 1, [PLACEHOLDER])
    add_question(db, 2, ["Pytanie w załączniku."])

    assert rebuild_interpellation_chunks(db, 10).total == 2
    assert keys(db) == [(1, None), (2, None)]


def test_placeholder_is_recognized_by_its_whole_text_with_any_chunk_size(db: Conn) -> None:
    add_question(db, 1)
    add_reply(db, 1, 0, "PDF", [BOUNDARY])
    add_reply(db, 1, 1, "REAL", [long_text("szpital", 3) + " " + PLACEHOLDER])

    rebuild_interpellation_chunks(db, 10, max_chars=60, overlap_chars=0)

    assert keys(db) == [(1, "REAL")]
    assert table(db)[-1][5] == PLACEHOLDER  # a short last chunk of a long answer stays


def test_reply_that_becomes_a_placeholder_or_a_real_answer(db: Conn) -> None:
    add_question(db, 1)
    add_reply(db, 1, 0, "AAA111", ["Tak."])
    add_reply(db, 1, 1, "BBB222", [PLACEHOLDER])
    rebuild_interpellation_chunks(db, 10)
    set_reply(db, "AAA111", [PLACEHOLDER])
    set_reply(db, "BBB222", ["Nie."])

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=1, written=1, deleted=1)
    assert keys(db) == [(1, "BBB222")]


# --- only differences are written ---


def test_second_rebuild_does_not_touch_any_row(db: Conn) -> None:
    three_interpellations(db)
    first = rebuild_interpellation_chunks(db, 10)
    before = versions(db)

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=first.total, written=0, deleted=0)
    assert versions(db) == before


def test_moved_reply_changes_nothing(db: Conn) -> None:
    three_interpellations(db)
    first = rebuild_interpellation_chunks(db, 10)
    before_rows, before = table(db), versions(db)
    # LONG and SHORT exchange their places
    for old, new in ((0, 100), (1, 0), (100, 1)):
        db.execute("UPDATE interpellation_reply SET seq = %s WHERE num = 1 AND seq = %s", (new, old))

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=first.total, written=0, deleted=0)
    assert table(db) == before_rows
    assert versions(db) == before


def test_changed_question_rewrites_only_its_own_chunk(db: Conn) -> None:
    three_interpellations(db)
    total = rebuild_interpellation_chunks(db, 10).total
    before = versions(db)
    set_question(db, 2, ["Czy na pewno?"])

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=total, written=1, deleted=0)
    assert table(db) == expected(db)
    after = versions(db)
    assert after.keys() == before.keys()
    assert {key for key in before if before[key] != after[key]} == {(2, None, 0)}


def test_changed_end_of_a_reply_keeps_the_chunks_before_it(db: Conn) -> None:
    three_interpellations(db)
    before_rows, before = rebuilt(db), versions(db)
    set_reply(db, "LONG", [long_text("szpital", 80) + " Jeszcze jedno."])

    result = rebuild_interpellation_chunks(db, 10)

    rows = table(db)
    assert rows == expected(db)
    different = [r for r in rows if r not in before_rows]
    assert 1 <= len(different) <= 2  # the last chunk, or a new one after it
    assert {r[1] for r in different} == {"LONG"}
    assert result == ChunkLoad(total=len(rows), written=len(different), deleted=0)
    after = versions(db)
    for kept in (r[:3] for r in rows if r in before_rows):
        assert after[kept] == before[kept]


def test_same_text_at_another_position_is_a_change(db: Conn) -> None:
    add_question(db, 1, ["Czy?"])
    rebuild_interpellation_chunks(db, 10)
    db.execute("UPDATE interpellation_chunk SET char_start = char_start + 5, char_end = char_end + 5")

    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=1, written=1, deleted=0)
    assert table(db) == expected(db)


def test_chunks_no_longer_produced_are_deleted(db: Conn) -> None:
    three_interpellations(db)
    before = rebuilt(db)
    question = len([r for r in before if r[:2] == (1, None)])
    long = len([r for r in before if r[1] == "LONG"])
    set_question(db, 1, ["Czy?"])  # one chunk instead of several
    set_reply(db, "LONG", ["Tak."])
    set_question(db, 2, None)
    set_reply(db, "THIRD", None)

    result = rebuild_interpellation_chunks(db, 10)

    assert table(db) == expected(db)
    assert keys(db) == [(1, None), (1, "LONG"), (1, "SHORT")]
    assert result == ChunkLoad(total=3, written=2, deleted=(question - 1) + (long - 1) + 1 + 1)


def test_removed_reply_loses_its_chunks(db: Conn) -> None:
    three_interpellations(db)
    rebuild_interpellation_chunks(db, 10)
    db.execute("DELETE FROM interpellation_reply WHERE key = 'SHORT'")
    left = table(db)

    # the foreign key has already deleted them
    assert rebuild_interpellation_chunks(db, 10) == ChunkLoad(total=len(left), written=0, deleted=0)
    assert keys(db) == [(1, None), (1, "LONG"), (2, None), (3, "THIRD")]


def test_reply_moved_to_another_interpellation_takes_its_chunks_with_it(db: Conn) -> None:
    add_question(db, 1)
    add_question(db, 2)
    add_reply(db, 1, 0, "AAA111", ["Tak."])
    rebuild_interpellation_chunks(db, 10)
    db.execute("UPDATE interpellation_reply SET num = 2 WHERE key = 'AAA111'")

    assert rebuild_interpellation_chunks(db, 10).total == 1
    assert keys(db) == [(2, "AAA111")]


def test_other_terms_are_never_touched(db: Conn) -> None:
    for term in (9, 10):  # the same numbers and keys in both terms
        three_interpellations(db, term)
        rebuild_interpellation_chunks(db, term)
    set_reply(db, "LONG", None, term=9)  # stale in term 9: only a rebuild of term 9 may delete it
    set_reply(db, "THIRD", ["Nie."], term=9)
    before_rows, before = table(db, 9), versions(db, 9)
    set_question(db, 1, None)  # term 10: rows to delete, to change and to add
    set_question(db, 2, ["Czy na pewno?"])
    set_reply(db, "SHORT", None)
    set_question(db, 3, ["Nowe."])

    result = rebuild_interpellation_chunks(db, 10)

    assert result.written == 2 and result.deleted > 1
    assert table(db) == expected(db)
    assert table(db, 9) == before_rows
    assert versions(db, 9) == before


def test_statement_chunks_and_interpellation_chunks_do_not_touch_each_other(db: Conn) -> None:
    add_statement(db, 1, (SPEAKER, ["Dziękuję."]))
    add_chunk(db, 1, text="Nieaktualne.")  # stale: only rebuild_chunks may correct it
    three_interpellations(db)
    statement_chunks = versions(db, relation="chunk")

    rebuild_interpellation_chunks(db, 10)

    assert versions(db, relation="chunk") == statement_chunks
    before = versions(db)
    set_question(db, 2, ["Czy na pewno?"])
    rebuild_chunks(db, 10)
    assert versions(db) == before


# --- sizes and transactions ---


def test_another_chunk_size_replaces_the_chunks(db: Conn) -> None:
    three_interpellations(db)
    default = rebuilt(db)

    small = rebuild_interpellation_chunks(db, 10, max_chars=300, overlap_chars=60)

    rows = table(db)
    assert rows == expected(db, max_chars=300, overlap_chars=60)
    assert len(rows) > len(default)
    assert small == ChunkLoad(total=len(rows), written=len([r for r in rows if r not in default]), deleted=0)

    back = rebuild_interpellation_chunks(db, 10)

    assert table(db) == default
    assert back == ChunkLoad(
        total=len(default),
        written=len([r for r in default if r not in rows]),
        deleted=len(rows) - len(default),
    )


@pytest.mark.parametrize(("max_chars", "overlap_chars"), [(100, 100), (100, -1), (0, 0)])
def test_wrong_size_is_an_error_before_any_work(
    db: Conn, database_url: str, max_chars: int, overlap_chars: int
) -> None:
    three_interpellations(db)
    before = rebuilt(db)

    with pytest.raises(ValueError):
        rebuild_interpellation_chunks(db, 10, max_chars=max_chars, overlap_chars=overlap_chars)

    assert table(db) == before
    with psycopg.connect(database_url) as closed:
        pass  # a closed connection: any query would be a psycopg error instead
    with pytest.raises(ValueError):
        rebuild_interpellation_chunks(closed, 10, max_chars=max_chars, overlap_chars=overlap_chars)


def test_rebuild_leaves_the_commit_to_the_caller(db: Conn) -> None:
    three_interpellations(db)

    rebuild_interpellation_chunks(db, 10)

    assert db.info.transaction_status == TransactionStatus.INTRANS
    db.rollback()
    assert table(db) == []


def test_a_failure_in_the_middle_changes_nothing(autocommit_db: Conn) -> None:
    # autocommit: without a transaction of its own every row would be stored or deleted at once
    db = autocommit_db
    three_interpellations(db)
    before = rebuilt(db)
    set_question(db, 1, ["Zmienione."])  # one changed row, the rest to delete
    add_question(db, 4, ["Nowe."])
    set_reply(db, "THIRD", ["ZAKAZANE"])
    add_reply(db, 4, 0, "FOURTH", ["ZAKAZANE"])
    db.execute(
        "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RAISE EXCEPTION 'refused by the test'; END $$"
    )
    db.execute(
        "CREATE TRIGGER refuse BEFORE INSERT OR UPDATE ON interpellation_chunk"
        " FOR EACH ROW WHEN (NEW.text = 'ZAKAZANE') EXECUTE FUNCTION refuse()"
    )

    with pytest.raises(psycopg.Error, match="refused by the test"):
        rebuild_interpellation_chunks(db, 10)

    assert table(db) == before


# --- load_cache ---


def write_lists(raw_dir: Path, *replies: JSON) -> None:
    write_list(raw_dir, interpellation(7, *replies), interpellation(8, reply("PDF888", onlyAttachment=True)))


def write_whole_cache(raw_dir: Path) -> None:
    """The statement fixtures of 2026-11-18 and two interpellations with their bodies."""
    write_cache(raw_dir)
    mps = [*MPS, mp(ANNA, "Anna", "Nowak"), mp(PIOTR, "Piotr", "Zieliński")]
    (raw_dir / "term10/MP.json").write_text(json.dumps(mps), encoding="utf-8")
    write_lists(raw_dir, reply("AAA111"), reply("BBB222"), reply("CCC333"))
    write_body(raw_dir, 7, long_text("budżet", 60))
    write_body(raw_dir, 7, "Odpowiedź A", key="AAA111")
    write_body(raw_dir, 7, PLACEHOLDER, key="BBB222")
    write_body(raw_dir, 7, long_text("szpital", 60), key="CCC333")
    write_body(raw_dir, 8, "Czy?")


def test_load_cache_builds_the_chunks_of_the_interpellations_it_loads(empty_db: Conn, tmp_path: Path) -> None:
    write_whole_cache(tmp_path)

    first = load_cache(empty_db, tmp_path, 10)

    rows = table(empty_db)
    assert rows == expected(empty_db)
    assert keys(empty_db) == [(7, None), (7, "AAA111"), (7, "CCC333"), (8, None)]
    assert first.interpellation_chunks == ChunkLoad(total=len(rows), written=len(rows), deleted=0)
    statements = len(versions(empty_db, relation="chunk"))
    assert first.chunks == ChunkLoad(total=statements, written=statements, deleted=0)  # only the statements

    before = versions(empty_db)
    again = load_cache(empty_db, tmp_path, 10)

    assert again.interpellation_chunks == ChunkLoad(total=len(rows), written=0, deleted=0)
    assert versions(empty_db) == before


def test_load_cache_follows_the_replies_of_the_new_list(empty_db: Conn, tmp_path: Path) -> None:
    write_whole_cache(tmp_path)
    load_cache(empty_db, tmp_path, 10)
    before = versions(empty_db)
    # DDD444 is new and moves CCC333, AAA111 is gone
    write_lists(tmp_path, reply("DDD444"), reply("BBB222"), reply("CCC333"))
    write_body(tmp_path, 7, "Odpowiedź D", key="DDD444")
    write_body(tmp_path, 8, "Czy na pewno?")

    result = load_cache(empty_db, tmp_path, 10)

    assert table(empty_db) == expected(empty_db)
    assert keys(empty_db) == [(7, None), (7, "CCC333"), (7, "DDD444"), (8, None)]
    assert result.interpellation_chunks == ChunkLoad(total=len(before), written=2, deleted=0)
    after = versions(empty_db)
    same = {key for key in before if after.get(key) == before[key]}
    assert same == before.keys() - {(7, "AAA111", 0), (8, None, 0)}


def test_load_cache_moved_replies_keep_their_chunks(empty_db: Conn, tmp_path: Path) -> None:
    write_whole_cache(tmp_path)
    load_cache(empty_db, tmp_path, 10)
    before = versions(empty_db)
    write_lists(tmp_path, reply("CCC333"), reply("AAA111"), reply("BBB222"))

    result = load_cache(empty_db, tmp_path, 10)

    assert result.interpellations is not None and result.interpellations.updated == 1
    assert result.interpellation_chunks == ChunkLoad(total=len(before), written=0, deleted=0)
    assert versions(empty_db) == before


def test_load_cache_without_the_list_rebuilds_from_the_database(empty_db: Conn, tmp_path: Path) -> None:
    write_whole_cache(tmp_path)
    load_cache(empty_db, tmp_path, 10)
    rows = table(empty_db)
    empty_db.execute("DELETE FROM interpellation_chunk")  # e.g. loaded before there were chunks
    (tmp_path / "term10/interpellations.json").unlink()

    result = load_cache(empty_db, tmp_path, 10)

    assert result.interpellations is None
    assert result.interpellation_chunks == ChunkLoad(total=len(rows), written=len(rows), deleted=0)
    assert table(empty_db) == rows


def test_load_cache_without_any_interpellations(empty_db: Conn, tmp_path: Path) -> None:
    write_cache(tmp_path)

    result = load_cache(empty_db, tmp_path, 10)

    assert result.interpellation_chunks == ChunkLoad(total=0, written=0, deleted=0)


# --- main ---


@pytest.fixture
def cli(tmp_path: Path, empty_database_url: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A committed throw-away database and a raw dir, both given to main() through the environment."""
    apply_migrations(empty_database_url, MIGRATIONS_DIR)
    monkeypatch.setenv("SEJM_DATABASE_URL", empty_database_url)
    monkeypatch.setenv("SEJM_RAW_DIR", str(tmp_path))
    monkeypatch.setenv("SEJM_TERM", "10")
    return tmp_path, empty_database_url


def test_main_prints_both_numbers_of_chunks(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_whole_cache(raw_dir)

    for _ in range(2):  # the second time nothing is written, the numbers are still the totals
        assert main() == 0
        out = capsys.readouterr().out
        with psycopg.connect(url) as conn:
            statements, interpellations = len(versions(conn, relation="chunk")), len(table(conn))
        assert statements != interpellations > 4
        assert re.search(rf"\b{statements} chunks, {interpellations} interpellation chunks\b", out), out


def test_main_without_the_list_prints_0_interpellation_chunks(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    write_cache(cli[0])

    assert main() == 0
    assert re.search(r"\b[1-9]\d* chunks, 0 interpellation chunks\b", capsys.readouterr().out)


# --- everything downloaded ---


def candidate_ids() -> set[str]:
    """Interpellations named by the evaluation questions: interpelacja:10/{num}."""
    found: set[str] = set()
    for path in (ROOT / "eval").glob("*.jsonl"):
        found.update(re.findall(r'"(interpelacja:10/\d+)"', path.read_text(encoding="utf-8")))
    return found


@pytest.mark.slow
@pytest.mark.skipif(
    not (RAW_DIR / "term10/interpellations.json").exists() or not (RAW_DIR / "term10/MP.json").exists(),
    reason="no interpellations or MP list in data/raw",
)
def test_chunks_of_every_cached_interpellation_are_built_once(empty_db: Conn) -> None:
    db = empty_db
    mps: JSON = json.loads((RAW_DIR / "term10/MP.json").read_text(encoding="utf-8"))
    load_mps(db, 10, mps)
    load_interpellations(db, RAW_DIR, 10)  # once: a download may be running

    first = rebuild_interpellation_chunks(db, 10)
    before = versions(db)
    second = rebuild_interpellation_chunks(db, 10)

    assert first == ChunkLoad(total=len(before), written=len(before), deleted=0)
    assert second == ChunkLoad(total=len(before), written=0, deleted=0)
    assert versions(db) == before
    assert table(db) == expected(db)
    assert db.execute("SELECT count(*) FROM search_source").fetchone() == (len(before),)

    with_text = db.execute(
        "SELECT 'interpelacja:10/' || num FROM interpellation WHERE btrim(array_to_string(paragraphs, ''))"
        " <> ''"
    ).fetchall()
    in_view = db.execute(
        "SELECT DISTINCT source_id FROM search_source WHERE kind = 'interpellation'"
    ).fetchall()
    assert candidate_ids()
    assert candidate_ids() & {str(r[0]) for r in with_text} <= {str(r[0]) for r in in_view}
