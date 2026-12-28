"""Search chunks in the database: table, view, rebuild after every load. Throw-away database.

Contract under test (migration 002_chunk.sql, sejm.db.chunks, sejm.db.load); how one text is split is tested
in tests/search/test_chunks.py:
- table chunk (term, sitting, day, num, seq, idx, speaker_label, char_start, char_end, text), primary key
  (term, sitting, day, num, seq, idx); idx counts the chunks of one segment from 0. It references statement
  (ON DELETE CASCADE) and not statement_segment: a load deletes and reinserts the segments, and the chunks
  (later their embeddings) must survive that
- view chunk_source: one row per chunk with all columns of chunk and the metadata of its statement (mp_id,
  speaker_name, speaker_function, club_id on the statement's day, unspoken, agenda_*, source_url). The first
  four describe the main speaker of the statement, so they are NULL when somebody else speaks in the chunk
  (the chair). Labels are compared without case: the source has "Sekretarz Stanu" and "Sekretarz stanu"
- rebuild_chunks(conn, term, *, max_chars=MAX_CHARS, overlap_chars=OVERLAP_CHARS)
  -> ChunkLoad(total, written, deleted), one transaction
    - the chunks of a term are split_text of each segment, also the short ones of the chair; one segment is
      one speaker, so a chunk never holds text of two segments
    - total = rows of the term afterwards; written = rows inserted or changed; deleted = rows no longer
      produced (a changed row counts only as written). An unchanged row is not written again
    - other terms are never touched
- load_cache(...) -> CacheLoad(..., chunks): rebuilds the chunks after the days are loaded; a second load of
  the same cache writes and deletes nothing
- main(): the summary line has the number of chunks ("N chunks", the total); exit codes are unchanged
"""

import json
import re
import shutil
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest
from psycopg import errors
from psycopg.pq import TransactionStatus

from sejm.db.chunks import ChunkLoad, rebuild_chunks
from sejm.db.load import load_cache, load_day, load_mps, main
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.jsontypes import JSON
from sejm.search.chunks import MAX_CHARS, OVERLAP_CHARS, split_text

from ..ingest.helpers import FIXTURES
from .conftest import temp_database
from .test_load import DAY_DIR, MPS, NUMS, PROCEEDINGS, write_day

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
Row = tuple[object, ...]

DAY = date(2026, 11, 18)
EARLIER = date(2024, 6, 5)
SPEAKER = "Poseł Jan Kowalski"
CHAIR = "Wicemarszałek Szymon Hołownia"
RAW_DIR = Path(__file__).parent.parent.parent / "data" / "raw"


def long_text(word: str, sentences: int) -> str:
    """Distinct sentences of about 50 characters."""
    return " ".join(f"Zdanie {i:03d} mówi o sprawie, którą jest {word}." for i in range(sentences))


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """Two terms with the same sitting, days and MP; rolled back after each test."""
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


def seed(conn: Conn) -> None:
    for term in (9, 10):
        conn.execute("INSERT INTO club (term, id) VALUES (%s, 'A'), (%s, 'B')", (term, term))
        conn.execute(
            "INSERT INTO mp (term, id, first_name, last_name, full_name, active)"
            " VALUES (%s, 1, 'Jan', 'Kowalski', 'Jan Kowalski', true)",
            (term,),
        )
        conn.execute("INSERT INTO sitting (term, number, title) VALUES (%s, 69, 'Posiedzenie')", (term,))
        conn.execute(
            "INSERT INTO sitting_day (term, sitting, day) VALUES (%s, 69, %s), (%s, 69, %s)",
            (term, EARLIER, term, DAY),
        )


def add_statement(
    conn: Conn,
    num: int,
    *segments: tuple[str, list[str]],
    term: int = 10,
    day: date = DAY,
    label: str = SPEAKER,
    mp_id: int | None = 1,
) -> None:
    """A statement with metadata in every column of the view, and its segments (label, paragraphs)."""
    conn.execute(
        "INSERT INTO statement (term, sitting, day, num, speaker_label, speaker_name, speaker_function,"
        " mp_id, unspoken, agenda_number, agenda_title, agenda_prints, source_url)"
        " VALUES (%s, 69, %s, %s, %s, 'Jan Kowalski', 'Poseł', %s, true, 16, 'Sprawozdanie', %s, %s)",
        (term, day, num, label, mp_id, ["3138", "3329"], f"https://example.test/{num}"),
    )
    set_segments(conn, num, *segments, term=term, day=day)


def set_segments(
    conn: Conn, num: int, *segments: tuple[str, list[str]], term: int = 10, day: date = DAY
) -> None:
    """Replace the segments the way a load does: delete them all and insert them again."""
    key = (term, day, num)
    conn.execute(
        "DELETE FROM statement_segment WHERE term = %s AND sitting = 69 AND day = %s AND num = %s", key
    )
    for seq, (label, paragraphs) in enumerate(segments):
        conn.execute(
            "INSERT INTO statement_segment (term, sitting, day, num, seq, speaker_label, paragraphs)"
            " VALUES (%s, 69, %s, %s, %s, %s, %s)",
            (*key, seq, label, paragraphs),
        )


def add_chunk(
    conn: Conn, num: int, *, seq: int = 0, idx: int = 0, label: str = SPEAKER, text: str = "Dziękuję."
) -> None:
    """A row written by hand, for the rules of the table and the view alone."""
    conn.execute(
        "INSERT INTO chunk (term, sitting, day, num, seq, idx, speaker_label, char_start, char_end, text)"
        " VALUES (10, 69, %s, %s, %s, %s, %s, 0, %s, %s)",
        (DAY, num, seq, idx, label, len(text), text),
    )


def table(db: Conn, term: int = 10) -> list[Row]:
    return db.execute(
        "SELECT sitting, day, num, seq, idx, speaker_label, char_start, char_end, text"
        " FROM chunk WHERE term = %s ORDER BY sitting, day, num, seq, idx",
        (term,),
    ).fetchall()


def expected(
    db: Conn, term: int = 10, max_chars: int = MAX_CHARS, overlap_chars: int = OVERLAP_CHARS
) -> list[Row]:
    """The rows that split_text gives for the segments stored now."""
    rows: list[Row] = []
    segments = db.execute(
        "SELECT sitting, day, num, seq, speaker_label, paragraphs"
        " FROM statement_segment WHERE term = %s ORDER BY sitting, day, num, seq",
        (term,),
    ).fetchall()
    for *key, label, paragraphs in segments:
        assert isinstance(paragraphs, list)
        texts = [str(p) for p in paragraphs]  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        for idx, c in enumerate(split_text(texts, max_chars=max_chars, overlap_chars=overlap_chars)):
            rows.append((*key, idx, label, c.start, c.end, c.text))
    return rows


def versions(db: Conn, term: int = 10) -> dict[Row, Row]:
    """Physical identity of each row: an unchanged row that was written again gets a new ctid / xmin."""
    rows = db.execute(
        "SELECT sitting, day, num, seq, idx, xmin::text, ctid::text FROM chunk WHERE term = %s", (term,)
    ).fetchall()
    return {r[:5]: r[5:] for r in rows}


def nums(rows: list[Row]) -> set[object]:
    return {r[2] for r in rows}


# --- migration and table ---


def columns(db: Conn, relation: str) -> set[object]:
    rows = db.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = %s",
        (relation,),
    ).fetchall()
    return {r[0] for r in rows}


CHUNK_COLUMNS = {
    "term",
    "sitting",
    "day",
    "num",
    "seq",
    "idx",
    "speaker_label",
    "char_start",
    "char_end",
    "text",
}


def test_migration_is_added_to_a_database_that_already_has_data(
    empty_database_url: str, tmp_path: Path
) -> None:
    shutil.copy(MIGRATIONS_DIR / "001_initial.sql", tmp_path)
    apply_migrations(empty_database_url, tmp_path)
    with psycopg.connect(empty_database_url) as conn:
        seed(conn)
        add_statement(conn, 1, (SPEAKER, ["Dziękuję."]))

    assert "002_chunk.sql" in apply_migrations(empty_database_url, MIGRATIONS_DIR)

    with psycopg.connect(empty_database_url) as conn:
        assert conn.execute("SELECT count(*) FROM statement_segment").fetchone() == (1,)
        assert table(conn) == []


def test_columns_of_the_table_and_the_view(db: Conn) -> None:
    assert columns(db, "chunk") == CHUNK_COLUMNS  # the metadata is only in the view
    assert columns(db, "chunk_source") >= CHUNK_COLUMNS | {
        "mp_id",
        "speaker_name",
        "speaker_function",
        "club_id",
        "unspoken",
        "agenda_number",
        "agenda_title",
        "agenda_prints",
        "source_url",
    }


def test_chunk_is_unique_by_segment_and_idx(db: Conn) -> None:
    add_statement(db, 1)
    add_chunk(db, 1, seq=0, idx=0)
    add_chunk(db, 1, seq=0, idx=1)
    add_chunk(db, 1, seq=1, idx=0)

    with pytest.raises(errors.UniqueViolation), db.transaction():
        add_chunk(db, 1, seq=1, idx=0, text="Inny tekst.")


def test_chunk_needs_a_statement(db: Conn) -> None:
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        add_chunk(db, 1)


def test_deleting_the_segments_keeps_the_chunks(db: Conn) -> None:
    add_statement(db, 1, (SPEAKER, ["Dziękuję."]))
    add_chunk(db, 1)

    db.execute("DELETE FROM statement_segment")

    assert len(table(db)) == 1


def test_deleting_the_statement_deletes_only_its_chunks(db: Conn) -> None:
    for num in (1, 2):
        add_statement(db, num, (SPEAKER, ["Dziękuję."]))
        add_chunk(db, num)

    db.execute("DELETE FROM statement WHERE num = 1")

    assert nums(table(db)) == {2}


# --- view chunk_source ---


def source(db: Conn, num: int, seq: int, day: date = DAY) -> tuple[Row, Row]:
    """One chunk in the view: (mp_id, speaker_name, speaker_function, club_id) and the other metadata."""
    rows = db.execute(
        "SELECT mp_id, speaker_name, speaker_function, club_id, day, unspoken, agenda_number, agenda_title,"
        " agenda_prints, source_url FROM chunk_source"
        " WHERE term = 10 AND sitting = 69 AND day = %s AND num = %s AND seq = %s",
        (day, num, seq),
    ).fetchall()
    assert len(rows) == 1, rows
    return rows[0][:4], rows[0][4:]


def add_club(db: Conn, club: str, during: str, term: int = 10) -> None:
    db.execute(
        "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source)"
        " VALUES (%s, 1, %s, %s::daterange, 'votes')",
        (term, club, during),
    )


def test_source_never_gives_the_chair_the_identity_of_the_main_speaker(db: Conn) -> None:
    add_club(db, "A", "[2023-11-13,)")
    add_statement(db, 1)
    add_chunk(db, 1, seq=0)
    add_chunk(db, 1, seq=1, label=CHAIR)
    add_chunk(db, 1, seq=2)  # the main speaker again

    metadata = (DAY, True, 16, "Sprawozdanie", ["3138", "3329"], "https://example.test/1")
    assert source(db, 1, 0) == ((1, "Jan Kowalski", "Poseł", "A"), metadata)
    assert source(db, 1, 1) == ((None, None, None, None), metadata)
    assert source(db, 1, 2) == ((1, "Jan Kowalski", "Poseł", "A"), metadata)
    labels = db.execute("SELECT speaker_label FROM chunk_source ORDER BY seq").fetchall()
    assert labels == [(SPEAKER,), (CHAIR,), (SPEAKER,)]


@pytest.mark.parametrize(
    ("statement_label", "chunk_label"),
    [
        ("Sekretarz stanu Jan Kowalski", "Sekretarz Stanu Jan Kowalski"),
        ("Sekretarz Stanu Jan Kowalski", "Sekretarz stanu Jan Kowalski"),
        ("Poseł Łukasz Świerk", "POSEŁ ŁUKASZ ŚWIERK"),
    ],
)
def test_source_compares_labels_without_case(db: Conn, statement_label: str, chunk_label: str) -> None:
    add_club(db, "A", "[2023-11-13,)")
    add_statement(db, 1, label=statement_label)
    add_chunk(db, 1, label=chunk_label)

    assert source(db, 1, 0)[0] == (1, "Jan Kowalski", "Poseł", "A")
    assert db.execute("SELECT speaker_label FROM chunk_source").fetchall() == [(chunk_label,)]


def test_source_gives_the_club_on_the_day_of_the_statement(db: Conn) -> None:
    add_club(db, "A", "[2023-11-13, 2025-03-01)")
    add_club(db, "B", "[2025-03-01,)")
    add_statement(db, 1, (SPEAKER, ["Dziękuję."]), day=EARLIER)
    add_statement(db, 1, (SPEAKER, ["Dziękuję."]), day=DAY)
    rebuild_chunks(db, 10)

    assert source(db, 1, 0, EARLIER)[0][3] == "A"
    assert source(db, 1, 0, DAY)[0][3] == "B"


def test_source_keeps_chunks_of_speakers_without_an_mp_or_a_club(db: Conn) -> None:
    add_statement(db, 1, mp_id=None)  # a minister from outside the Sejm
    add_chunk(db, 1)
    add_statement(db, 2)  # an MP with no known club on that day
    add_chunk(db, 2)

    assert source(db, 1, 0)[0] == (None, "Jan Kowalski", "Poseł", None)
    assert source(db, 2, 0)[0] == (1, "Jan Kowalski", "Poseł", None)


def test_source_has_exactly_one_row_per_chunk(db: Conn) -> None:
    for term in (9, 10):  # the same keys in two terms and on two days, with several club periods
        add_club(db, "A", "[2023-11-13, 2025-03-01)", term)
        add_club(db, "B", "[2025-03-01,)", term)
        for day in (EARLIER, DAY):
            for num in (1, 2):
                segments = [(SPEAKER, [long_text("budżet", 60)]), (CHAIR, ["Dziękuję."]), (SPEAKER, ["Tak."])]
                add_statement(db, num, *segments, term=term, day=day)
        rebuild_chunks(db, term)

    query = "SELECT term, sitting, day, num, seq, idx, speaker_label, char_start, char_end, text FROM "
    chunks = db.execute(query + "chunk ORDER BY 1, 2, 3, 4, 5, 6").fetchall()
    assert len(chunks) > 24  # the long segments have several chunks
    assert db.execute(query + "chunk_source ORDER BY 1, 2, 3, 4, 5, 6").fetchall() == chunks


# --- rebuild_chunks ---


def three_statements(db: Conn, term: int = 10) -> None:
    """1: long; 2: an exchange with the chair; 3: short."""
    add_statement(db, 1, (SPEAKER, [long_text("budżet", 60), long_text("szkoła", 60)]), term=term)
    exchange = [
        (SPEAKER, ["Panie Marszałku! Jeszcze jedno zdanie."]),
        (CHAIR, ["Dziękuję bardzo."]),
        (SPEAKER, [long_text("szpital", 50)]),
        (CHAIR, ["Czas minął.", "Dziękuję bardzo."]),
    ]
    add_statement(db, 2, *exchange, term=term)
    add_statement(db, 3, (SPEAKER, ["Wysoka Izbo!", "Dziękuję."]), term=term)


def test_every_segment_becomes_its_own_chunks(db: Conn) -> None:
    three_statements(db)

    result = rebuild_chunks(db, 10)

    rows = table(db)
    assert rows == expected(db)
    assert result == ChunkLoad(total=len(rows), written=len(rows), deleted=0)
    assert len([r for r in rows if r[2] == 1]) > 3  # split with the default size
    # the exchange: who speaks changes with the segment, and the short words of the chair are there too
    assert [(r[3], r[5], r[8]) for r in rows if r[2] == 2 and r[3] != 2] == [
        (0, SPEAKER, "Panie Marszałku! Jeszcze jedno zdanie."),
        (1, CHAIR, "Dziękuję bardzo."),
        (3, CHAIR, "Czas minął.\nDziękuję bardzo."),
    ]


def test_chunk_is_a_literal_part_of_its_segment(db: Conn) -> None:
    three_statements(db)
    rebuild_chunks(db, 10)

    literal = db.execute(
        "SELECT count(*) FROM chunk JOIN statement_segment s USING (term, sitting, day, num, seq)"
        " WHERE text = substr(array_to_string(s.paragraphs, E'\\n'), char_start + 1, char_end - char_start)"
        " AND chunk.speaker_label = s.speaker_label"
    ).fetchone()

    assert literal == (len(table(db)),)


def test_segment_without_text_has_no_chunks(db: Conn) -> None:
    add_statement(db, 1, (SPEAKER, []), (CHAIR, ["Dziękuję."]))

    assert rebuild_chunks(db, 10) == ChunkLoad(total=1, written=1, deleted=0)
    assert [(r[3], r[4]) for r in table(db)] == [(1, 0)]


def test_term_without_statements_has_no_chunks(db: Conn) -> None:
    assert rebuild_chunks(db, 10) == ChunkLoad(total=0, written=0, deleted=0)


def test_second_rebuild_does_not_touch_any_row(db: Conn) -> None:
    three_statements(db)
    first = rebuild_chunks(db, 10)
    before = versions(db)
    long = [long_text("budżet", 60), long_text("szkoła", 60)]
    set_segments(db, 1, (SPEAKER, long))  # a load inserts the same segments again

    again = rebuild_chunks(db, 10)

    assert again == ChunkLoad(total=first.total, written=0, deleted=0)
    assert versions(db) == before


def test_changed_text_rewrites_only_its_own_chunk(db: Conn) -> None:
    three_statements(db)
    total = rebuild_chunks(db, 10).total
    before = versions(db)
    set_segments(db, 3, (SPEAKER, ["Wysoka Izbo!", "Dziękuję bardzo."]))

    result = rebuild_chunks(db, 10)

    assert result == ChunkLoad(total=total, written=1, deleted=0)
    assert table(db) == expected(db)
    after = versions(db)
    assert {key for key in before if before[key] != after[key]} == {(69, DAY, 3, 0, 0)}


def test_change_at_the_end_of_a_long_text_keeps_the_chunks_before_it(db: Conn) -> None:
    three_statements(db)
    before_rows = table_after_rebuild(db)
    before = versions(db)
    changed = [long_text("budżet", 60), long_text("szkoła", 60) + " Jeszcze jedno."]
    set_segments(db, 1, (SPEAKER, changed))

    result = rebuild_chunks(db, 10)

    rows = table(db)
    assert rows == expected(db)
    different = [r for r in rows if r not in before_rows]
    assert 1 <= len(different) <= 2  # the last chunk, or a new one after it
    assert result == ChunkLoad(total=len(rows), written=len(different), deleted=0)
    kept = {r[:5] for r in rows if r in before_rows}
    assert {key: versions(db)[key] for key in kept} == {key: before[key] for key in kept}


def table_after_rebuild(db: Conn) -> list[Row]:
    rebuild_chunks(db, 10)
    return table(db)


def test_same_text_of_another_speaker_or_position_is_a_change(db: Conn) -> None:
    add_statement(db, 1, (SPEAKER, ["Dziękuję."]))
    rebuild_chunks(db, 10)
    set_segments(db, 1, (CHAIR, ["Dziękuję."]))  # the parser now recognizes who speaks

    assert rebuild_chunks(db, 10) == ChunkLoad(total=1, written=1, deleted=0)
    assert table(db) == expected(db)

    db.execute("UPDATE chunk SET char_start = char_start + 5, char_end = char_end + 5")
    assert rebuild_chunks(db, 10) == ChunkLoad(total=1, written=1, deleted=0)
    assert table(db) == expected(db)


def test_chunks_no_longer_produced_are_deleted(db: Conn) -> None:
    three_statements(db)
    before = table_after_rebuild(db)
    long_chunks = len([r for r in before if r[2] == 1])
    exchange_chunks = len([r for r in before if r[2] == 2])
    set_segments(db, 1, (SPEAKER, ["Dziękuję."]))  # one chunk instead of several
    set_segments(db, 2, (SPEAKER, ["Panie Marszałku! Jeszcze jedno zdanie."]))  # segments 1-3 are gone

    result = rebuild_chunks(db, 10)

    assert table(db) == expected(db)
    assert result == ChunkLoad(total=3, written=1, deleted=long_chunks - 1 + exchange_chunks - 1)


def test_statement_that_lost_all_its_segments_loses_its_chunks(db: Conn) -> None:
    add_statement(db, 1, (SPEAKER, ["Dziękuję."]))
    rebuild_chunks(db, 10)
    set_segments(db, 1)

    assert rebuild_chunks(db, 10) == ChunkLoad(total=0, written=0, deleted=1)
    assert table(db) == []


def test_other_terms_are_never_touched(db: Conn) -> None:
    for term in (9, 10):  # the same numbers in both terms
        three_statements(db, term=term)
        rebuild_chunks(db, term)
    set_segments(db, 3, term=9)  # stale in term 9: only a rebuild of term 9 may delete it
    before_rows, before_versions = table(db, 9), versions(db, 9)
    set_segments(db, 3)  # term 10: rows to delete, to change and to add
    set_segments(db, 1, (SPEAKER, ["Zmienione."]))
    add_statement(db, 4, (SPEAKER, ["Dziękuję."]))

    result = rebuild_chunks(db, 10)

    assert result.written == 2 and result.deleted > 0
    assert table(db) == expected(db)
    assert table(db, 9) == before_rows
    assert versions(db, 9) == before_versions


def test_another_chunk_size_replaces_the_chunks(db: Conn) -> None:
    three_statements(db)
    default = table_after_rebuild(db)

    small = rebuild_chunks(db, 10, max_chars=300, overlap_chars=60)

    rows = table(db)
    assert rows == expected(db, max_chars=300, overlap_chars=60)
    assert small.total == len(rows) > len(default)
    assert small.written == len([r for r in rows if r not in default])
    assert small.deleted == 0

    back = rebuild_chunks(db, 10)

    assert table(db) == default
    assert back == ChunkLoad(
        total=len(default),
        written=len([r for r in default if r not in rows]),
        deleted=len(rows) - len(default),
    )


def test_wrong_size_is_an_error_and_changes_nothing(db: Conn) -> None:
    three_statements(db)
    before = table_after_rebuild(db)

    with pytest.raises(ValueError):
        rebuild_chunks(db, 10, max_chars=100, overlap_chars=100)

    assert table(db) == before


def test_rebuild_leaves_the_commit_to_the_caller(db: Conn) -> None:
    three_statements(db)

    rebuild_chunks(db, 10)

    assert db.info.transaction_status == TransactionStatus.INTRANS
    db.rollback()
    assert table(db) == []


def test_a_failure_in_the_middle_changes_nothing(autocommit_db: Conn) -> None:
    # autocommit: without a transaction of its own every row would be stored or deleted at once
    db = autocommit_db
    three_statements(db)
    before = table_after_rebuild(db)
    set_segments(db, 1, (SPEAKER, ["Zmienione."]))  # one changed row, the rest to delete
    set_segments(db, 3, (SPEAKER, ["ZAKAZANE"]))
    db.execute(
        "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RAISE EXCEPTION 'refused by the test'; END $$"
    )
    db.execute(
        "CREATE TRIGGER refuse BEFORE INSERT OR UPDATE ON chunk"
        " FOR EACH ROW WHEN (NEW.text = 'ZAKAZANE') EXECUTE FUNCTION refuse()"
    )

    with pytest.raises(psycopg.Error, match="refused by the test"):
        rebuild_chunks(db, 10)

    assert table(db) == before


# --- load_cache ---


def write_cache(raw_dir: Path) -> None:
    """The real statement fixtures of 2026-11-18, in the layout of data/raw."""
    write_day(raw_dir, NUMS)
    (raw_dir / "term10/MP.json").write_text(json.dumps(MPS), encoding="utf-8")
    (raw_dir / "term10/proceedings.json").write_text(json.dumps(PROCEEDINGS), encoding="utf-8")


def test_load_cache_builds_the_chunks(empty_db: Conn, tmp_path: Path) -> None:
    write_cache(tmp_path)

    result = load_cache(empty_db, tmp_path, 10)

    rows = table(empty_db)
    assert rows == expected(empty_db)
    assert nums(rows) == {1, 2, 3, 25, 80, 103, 235, 353}
    assert result.chunks == ChunkLoad(total=len(rows), written=len(rows), deleted=0)
    # statement 235: seven segments, three of them the chair's
    assert empty_db.execute(
        "SELECT DISTINCT seq, speaker_name FROM chunk_source WHERE num = 235 ORDER BY seq"
    ).fetchall() == [(seq, None if seq % 2 else "Wojciech Wrochna") for seq in range(7)]


def test_second_load_cache_does_not_touch_any_chunk(empty_db: Conn, tmp_path: Path) -> None:
    write_cache(tmp_path)
    first = load_cache(empty_db, tmp_path, 10)
    before = versions(empty_db)

    again = load_cache(empty_db, tmp_path, 10)

    assert again.chunks == ChunkLoad(total=first.chunks.total, written=0, deleted=0)
    assert versions(empty_db) == before


def test_load_cache_follows_a_corrected_transcript(empty_db: Conn, tmp_path: Path) -> None:
    write_cache(tmp_path)
    first = load_cache(empty_db, tmp_path, 10)
    transcripts = tmp_path / DAY_DIR / "transcripts"
    shutil.copy(FIXTURES / "t10_p69_2026-11-18_002.html", transcripts / "235.html")  # a shorter text

    again = load_cache(empty_db, tmp_path, 10)

    assert table(empty_db) == expected(empty_db)
    assert again.chunks.total == len(table(empty_db)) < first.chunks.total
    assert again.chunks.written == len([r for r in table(empty_db) if r[2] == 235])
    assert again.chunks.deleted == first.chunks.total - again.chunks.total


# --- main ---


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, str]]:
    """A committed throw-away database and a raw dir, both given to main() through the environment."""
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        monkeypatch.setenv("SEJM_DATABASE_URL", url)
        monkeypatch.setenv("SEJM_RAW_DIR", str(tmp_path))
        monkeypatch.setenv("SEJM_TERM", "10")
        yield tmp_path, url


def stored_chunks(url: str) -> int:
    with psycopg.connect(url) as conn:
        return len(table(conn))


def test_main_prints_the_number_of_chunks_and_exits_0(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_cache(raw_dir)

    for _ in range(2):  # the second time nothing is written, the number is still the total
        assert main() == 0
        out = capsys.readouterr().out
        assert stored_chunks(url) > 8
        assert re.search(rf"\b{stored_chunks(url)} chunks\b", out), out
        assert "8 statements" in out
        assert "0 skipped" in out


def test_main_skipped_statement_exits_1_and_the_rest_has_chunks(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_cache(raw_dir)
    (raw_dir / DAY_DIR / "transcripts" / "2.html").unlink()

    assert main() == 1

    out = capsys.readouterr().out
    assert "1 skipped" in out
    assert stored_chunks(url) > 7
    assert re.search(rf"\b{stored_chunks(url)} chunks\b", out), out


# --- everything downloaded ---

CACHED_DAYS = sorted(
    (int(p.parent.parent.name), date.fromisoformat(p.parent.name))
    for p in RAW_DIR.glob("term10/proceedings/*/*/transcripts.json")
)


@pytest.mark.slow
@pytest.mark.skipif(
    not CACHED_DAYS or not (RAW_DIR / "term10/MP.json").exists(), reason="no downloaded days in data/raw"
)
def test_chunks_of_every_cached_day_are_built_once(empty_db: Conn) -> None:
    db = empty_db
    mps: JSON = json.loads((RAW_DIR / "term10/MP.json").read_text(encoding="utf-8"))
    load_mps(db, 10, mps)
    for sitting in {s for s, _ in CACHED_DAYS}:
        db.execute("INSERT INTO sitting (term, number, title) VALUES (10, %s, 'test')", (sitting,))
    for sitting, day in CACHED_DAYS:
        load_day(db, RAW_DIR, 10, sitting, day)

    first = rebuild_chunks(db, 10)
    before = versions(db)
    load_day(db, RAW_DIR, 10, *CACHED_DAYS[-1])
    second = rebuild_chunks(db, 10)

    assert first == ChunkLoad(total=len(before), written=len(before), deleted=0)
    assert second == ChunkLoad(total=len(before), written=0, deleted=0)
    assert versions(db) == before
    assert table(db) == expected(db)
    assert db.execute("SELECT count(*) FROM chunk_source").fetchone() == (len(before),)
