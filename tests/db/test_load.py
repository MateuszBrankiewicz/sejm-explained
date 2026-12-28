"""Loading the raw cache (data/raw) into the database. Real statement fixtures, throw-away database.

Contract under test (sejm.db.load):
- load_mps(conn, term, mps_json) -> MpLoad: upserts rows from term{term}/MP (tests/db/test_mps.py)
- load_sittings(conn, term, proceedings_json) -> int: upserts sitting rows (number > 0) from
  term{term}/proceedings; entries without an int number > 0 are skipped with a warning
- load_day(conn, raw_dir, term, sitting, day) -> DayLoad(day, statements, failed)
    reads <raw_dir>/term{term}/proceedings/{sitting}/{day}/transcripts.json and transcripts/{num}.html
    - the sitting must be loaded first, otherwise ValueError (clear message, not a foreign key error)
    - upserts sitting_day (day_number from the transcript header)
    - one row per listed statement with num > 0 (num 0, the day overview, is not stored)
    - list metadata: name, function, memberID (0 -> mp_id NULL), rapporteur, secretary, unspoken,
      start/end time; API times have no zone and are Warsaw local time; an end before the start
      (the API sometimes says 1971) is stored as NULL with a warning
    - parser output: speaker label, agenda item (number may be NULL), agenda prints, segments
    - a statement is replaced as a whole: its old segments are removed
    - a statement that cannot be loaded (HTML missing from the cache, parse error, memberID not in
      the mp table) is skipped and recorded in failed {num: reason}; the rest of the day is loaded
- load_cache(conn, raw_dir, term) -> CacheLoad(mps, sittings, days, votings, memberships, prints,
  interpellations, chunks, interpellation_chunks):
  MP.json, clubs.json and proceedings.json, then every cached day that has transcripts.json, in date order
  (MPs and clubs: tests/db/test_mps.py; votings: tests/db/test_votings.py; memberships:
  tests/db/test_memberships.py; prints, None when prints.json is not cached: tests/db/test_prints.py;
  interpellations, None when interpellations.json is not cached: tests/db/test_interpellations.py;
  chunks: tests/db/test_chunks.py; interpellation_chunks: tests/db/test_interpellation_chunks.py)
- idempotence (roadmap M1): a second load of the same cache does not change the number of rows
"""

import dataclasses
import json
import shutil
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest

from sejm.db.load import CacheLoad, DayLoad, MpLoad, load_cache, load_day, load_mps, load_sittings
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.jsontypes import JSON

from ..ingest.helpers import FIXTURES
from .conftest import temp_database

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
DAY = date(2026, 11, 18)
NUMS = [0, 1, 2, 3, 25, 80, 103, 235, 353]  # all statement fixtures of 2026-11-18
DAY_DIR = "term10/proceedings/69/2026-11-18"


def mp(id_: int, first: str, last: str, *, active: bool = True) -> JSON:
    return {
        "id": id_,
        "firstName": first,
        "lastName": last,
        "firstLastName": f"{first} {last}",
        "active": active,
        "districtNum": 13,
        "districtName": "Kraków",
        "club": "KO",
    }


# memberIDs used by the fixtures above (from t10_p69_2026-11-18_list.json)
MPS: list[JSON] = [
    mp(69, "Bartłomiej", "Dorywalski"),
    mp(468, "Lidia", "Czechak"),
    mp(90, "Krzysztof", "Gawkowski"),
    mp(406, "Jarosław", "Wałęsa"),
    mp(145, "Marcin", "Józefaciuk"),
    mp(81, "Roman", "Fritz"),
]
PROCEEDINGS: list[JSON] = [
    {"number": 69, "title": "69. Posiedzenie Sejmu RP", "dates": ["2026-11-17", "2026-11-18", "2026-11-19"]},
    {"number": 0, "title": "Posiedzenie planowane", "dates": []},
]


def write_day(raw_dir: Path, nums: list[int]) -> None:
    """Cache layout written by `make fetch`, filled with the real fixtures of 2026-11-18."""
    listing = json.loads((FIXTURES / "t10_p69_2026-11-18_list.json").read_text(encoding="utf-8"))
    listing["statements"] = [s for s in listing["statements"] if s["num"] in nums]
    day = raw_dir / DAY_DIR
    (day / "transcripts").mkdir(parents=True)
    (day / "transcripts.json").write_text(json.dumps(listing, ensure_ascii=False), encoding="utf-8")
    for n in nums:
        shutil.copy(FIXTURES / f"t10_p69_2026-11-18_{n:03d}.html", day / "transcripts" / f"{n}.html")


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """Rolled back after each test."""
    with psycopg.connect(database_url) as conn:
        yield conn
        conn.rollback()


@pytest.fixture
def raw_dir(tmp_path: Path) -> Path:
    write_day(tmp_path, NUMS)
    return tmp_path


@pytest.fixture
def loaded(db: Conn, raw_dir: Path) -> DayLoad:
    load_mps(db, 10, MPS)
    load_sittings(db, 10, PROCEEDINGS)
    return load_day(db, raw_dir, 10, 69, DAY)


def one(db: Conn, query: str, *params: object) -> tuple[object, ...]:
    row = db.execute(query, params).fetchone()  # pyright: ignore[reportArgumentType]
    assert row is not None, f"no row for: {query} {params}"
    return row


def count(db: Conn, table: str) -> object:
    return one(db, f"SELECT count(*) FROM {table}")[0]  # pyright: ignore[reportArgumentType]


def statement(db: Conn, num: int, columns: str) -> tuple[object, ...]:
    return one(
        db,
        f"SELECT {columns} FROM statement WHERE term = 10 AND sitting = 69 AND day = %s AND num = %s",
        DAY,
        num,
    )


# --- MPs and sittings ---


def test_mps_are_upserted(db: Conn) -> None:
    assert load_mps(db, 10, MPS) == MpLoad(total=6, added=6, updated=0)
    load_mps(db, 10, [mp(468, "Lidia", "Czechak", active=False)])  # mandate expired since

    assert count(db, "mp") == 6
    assert one(db, "SELECT full_name, active, district_num FROM mp WHERE term = 10 AND id = 468") == (
        "Lidia Czechak",
        False,
        13,
    )


def test_sittings_are_upserted_and_planned_number_zero_is_skipped(db: Conn) -> None:
    assert load_sittings(db, 10, PROCEEDINGS) == 1
    assert load_sittings(db, 10, PROCEEDINGS) == 1

    assert count(db, "sitting") == 1
    assert one(db, "SELECT title FROM sitting WHERE term = 10 AND number = 69") == (
        "69. Posiedzenie Sejmu RP",
    )


def test_day_of_a_sitting_not_loaded_is_a_clear_error(db: Conn, raw_dir: Path) -> None:
    with pytest.raises(ValueError, match="69"):
        load_day(db, raw_dir, 10, 69, DAY)


# --- one day ---


def test_every_listed_statement_except_the_overview_is_stored(db: Conn, loaded: DayLoad) -> None:
    assert loaded == DayLoad(day=DAY, statements=8, failed={})
    nums = [r[0] for r in db.execute("SELECT num FROM statement ORDER BY num")]
    assert nums == [1, 2, 3, 25, 80, 103, 235, 353]
    assert one(
        db, "SELECT day_number FROM sitting_day WHERE term = 10 AND sitting = 69 AND day = %s", DAY
    ) == (2,)


def test_list_metadata_is_stored(db: Conn, loaded: DayLoad) -> None:
    assert statement(db, 2, "speaker_label, speaker_name, speaker_function, mp_id") == (
        "Poseł Lidia Czechak",
        "Lidia Czechak",
        "Poseł",
        468,
    )
    assert statement(db, 3, "mp_id")[0] is None  # minister from outside the Sejm: memberID 0
    assert statement(db, 25, "mp_id")[0] == 90  # minister who is also an MP keeps the link
    assert statement(db, 80, "rapporteur")[0] is True
    assert statement(db, 1, "secretary")[0] is True


def test_times_are_warsaw_local_time(db: Conn, loaded: DayLoad) -> None:
    started, ended = statement(db, 2, "started_at, ended_at")

    # 09:07:44 in Warsaw in November (CET, UTC+1)
    assert started == datetime(2026, 11, 18, 8, 7, 44, tzinfo=UTC)
    assert ended == datetime(2026, 11, 18, 8, 10, 5, tzinfo=UTC)


def test_end_before_start_is_stored_as_unknown_end(db: Conn, raw_dir: Path) -> None:
    path = raw_dir / DAY_DIR / "transcripts.json"
    listing = json.loads(path.read_text(encoding="utf-8"))
    entry = next(s for s in listing["statements"] if s["num"] == 2)
    entry["endDateTime"] = "1971-06-08T14:06:40"  # real API answer: sitting 63, 2026-07-31, statement 69
    path.write_text(json.dumps(listing), encoding="utf-8")
    load_mps(db, 10, MPS)
    load_sittings(db, 10, PROCEEDINGS)

    result = load_day(db, raw_dir, 10, 69, DAY)

    assert result.failed == {}
    assert statement(db, 2, "started_at IS NOT NULL, ended_at") == (True, None)


def test_unspoken_text_has_no_times(db: Conn, loaded: DayLoad) -> None:
    assert statement(db, 103, "unspoken, started_at, ended_at") == (True, None, None)


def test_agenda_item_and_prints(db: Conn, loaded: DayLoad) -> None:
    number, title, prints = statement(db, 80, "agenda_number, agenda_title, agenda_prints")
    assert number == 16
    assert isinstance(title, str) and title.endswith("(druki nr 3138 i 3329).")
    assert prints == ["3138", "3329"]
    assert statement(db, 353, "agenda_number, agenda_title, agenda_prints") == (None, "Oświadczenia.", [])
    assert statement(db, 1, "agenda_number, agenda_title") == (None, None)


def test_segments_keep_who_speaks(db: Conn, loaded: DayLoad) -> None:
    rows = db.execute(
        "SELECT seq, speaker_label, paragraphs, interjections FROM statement_segment"
        " WHERE term = 10 AND sitting = 69 AND day = %s AND num = 235 ORDER BY seq",
        (DAY,),
    ).fetchall()
    expected = json.loads((FIXTURES / "t10_p69_2026-11-18_235.json").read_text(encoding="utf-8"))["segments"]

    assert [r[0] for r in rows] == list(range(len(expected)))
    assert [r[1] for r in rows] == [s["speaker_label"] for s in expected]
    assert [r[2] for r in rows] == [s["paragraphs"] for s in expected]
    assert [r[3] for r in rows] == [s["interjections"] for s in expected]


# --- reloading ---


def test_second_load_does_not_change_the_number_of_rows(db: Conn, raw_dir: Path, loaded: DayLoad) -> None:
    before = [count(db, t) for t in ("sitting_day", "statement", "statement_segment")]

    again = load_day(db, raw_dir, 10, 69, DAY)

    assert again == loaded
    assert [count(db, t) for t in ("sitting_day", "statement", "statement_segment")] == before


def test_reloaded_statement_loses_segments_it_no_longer_has(db: Conn, raw_dir: Path, loaded: DayLoad) -> None:
    # 235 had 7 segments; replace its HTML with a single-speaker statement (002 relabelled)
    html = (FIXTURES / "t10_p69_2026-11-18_002.html").read_text(encoding="utf-8")
    (raw_dir / DAY_DIR / "transcripts" / "235.html").write_text(html, encoding="utf-8")

    load_day(db, raw_dir, 10, 69, DAY)

    n = one(db, "SELECT count(*) FROM statement_segment WHERE num = 235")[0]
    assert n == 1


# --- failures ---


def test_statement_missing_from_the_cache_is_skipped(db: Conn, raw_dir: Path) -> None:
    (raw_dir / DAY_DIR / "transcripts" / "2.html").unlink()  # e.g. `make fetch` failed on it
    load_mps(db, 10, MPS)
    load_sittings(db, 10, PROCEEDINGS)

    result = load_day(db, raw_dir, 10, 69, DAY)

    assert list(result.failed) == [2]
    assert result.statements == 7
    assert count(db, "statement") == 7


def test_statement_of_an_unknown_mp_is_skipped(db: Conn, raw_dir: Path) -> None:
    load_mps(db, 10, [m for m in MPS if isinstance(m, dict) and m["id"] != 468])
    load_sittings(db, 10, PROCEEDINGS)

    result = load_day(db, raw_dir, 10, 69, DAY)

    assert list(result.failed) == [2]
    assert "468" in result.failed[2]
    assert result.statements == 7


def test_unparsable_statement_is_skipped(db: Conn, raw_dir: Path) -> None:
    (raw_dir / DAY_DIR / "transcripts" / "3.html").write_text("<html>Proxy Error</html>", encoding="utf-8")
    load_mps(db, 10, MPS)
    load_sittings(db, 10, PROCEEDINGS)

    result = load_day(db, raw_dir, 10, 69, DAY)

    assert list(result.failed) == [3]
    assert result.statements == 7


# --- the whole cache ---


def test_load_cache_reads_mps_sittings_and_every_cached_day(db: Conn, raw_dir: Path) -> None:
    from sejm.db.chunks import ChunkLoad

    (raw_dir / "term10").mkdir(exist_ok=True)
    (raw_dir / "term10/MP.json").write_text(json.dumps(MPS), encoding="utf-8")
    (raw_dir / "term10/proceedings.json").write_text(json.dumps(PROCEEDINGS), encoding="utf-8")
    (raw_dir / "term10/proceedings/69/2026-11-19/transcripts").mkdir(parents=True)  # no list: not published

    result = load_cache(db, raw_dir, 10)

    chunks = count(db, "chunk")
    assert isinstance(chunks, int) and chunks > 0
    # no votings cached: each of the 6 active MPs gets one open period from the MP list snapshot
    assert result == CacheLoad(
        mps=MpLoad(total=6, added=6, updated=0),
        sittings=1,
        days=[DayLoad(day=DAY, statements=8, failed={})],
        votings=[],
        memberships=6,
        prints=None,  # no prints.json in this cache
        interpellations=None,  # no interpellations.json either
        chunks=ChunkLoad(total=chunks, written=chunks, deleted=0),
        interpellation_chunks=ChunkLoad(total=0, written=0, deleted=0),
    )
    # the second load gives the same, except that no MP is new and no chunk has to be written
    assert load_cache(db, raw_dir, 10) == dataclasses.replace(
        result,
        mps=MpLoad(total=6, added=0, updated=0),
        chunks=ChunkLoad(total=chunks, written=0, deleted=0),
    )
    assert count(db, "statement") == 8
