"""Loading every cached day in data/raw (whatever `make fetch` has downloaded) into a throw-away database.

Skipped when data/raw has no MP list or no cached day. The sittings are inserted by hand, because the
proceedings list may be missing from the cache (the API did not serve it on 2026-12-19).
The prints test is skipped when data/raw has no term10/prints.json.
"""

import json
import re
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest

from sejm.db.load import load_day, load_mps
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.db.votings import load_votings
from sejm.jsontypes import JSON

from .conftest import temp_database

pytestmark = [pytest.mark.db, pytest.mark.slow]

RAW_DIR = Path(__file__).parent.parent.parent / "data" / "raw"
CACHED_DAYS = sorted(
    (int(p.parent.parent.name), date.fromisoformat(p.parent.name))
    for p in RAW_DIR.glob("term10/proceedings/*/*/transcripts.json")
)


@pytest.fixture
def db() -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    if not (RAW_DIR / "term10/MP.json").exists():
        pytest.skip("no data/raw/term10/MP.json")
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        with psycopg.connect(url) as conn:
            mps: JSON = json.loads((RAW_DIR / "term10/MP.json").read_text(encoding="utf-8"))
            load_mps(conn, 10, mps)
            yield conn


@pytest.mark.parametrize(("sitting", "day"), CACHED_DAYS, ids=[f"{s}-{d}" for s, d in CACHED_DAYS])
def test_cached_day_loads_completely_and_twice_the_same(
    db: psycopg.Connection[tuple[object, ...]], sitting: int, day: date
) -> None:
    db.execute(
        "INSERT INTO sitting (term, number, title) VALUES (10, %s, 'test') ON CONFLICT DO NOTHING", (sitting,)
    )
    listing = json.loads(
        (RAW_DIR / f"term10/proceedings/{sitting}/{day}/transcripts.json").read_text("utf-8")
    )
    listed = len([s for s in listing["statements"] if s["num"] > 0])

    first = load_day(db, RAW_DIR, 10, sitting, day)
    rows = [db.execute(f"SELECT count(*) FROM {t}").fetchone() for t in ("statement", "statement_segment")]
    second = load_day(db, RAW_DIR, 10, sitting, day)

    assert first.failed == {}
    assert first.statements == listed
    assert second == first
    assert [
        db.execute(f"SELECT count(*) FROM {t}").fetchone() for t in ("statement", "statement_segment")
    ] == rows


CACHED_VOTING_SITTINGS = sorted(
    int(p.name) for p in RAW_DIR.glob("term10/votings/*") if p.is_dir() and p.name.isdigit()
)


@pytest.mark.parametrize("sitting", CACHED_VOTING_SITTINGS)
def test_cached_votings_load_completely_and_match_their_counts(
    db: psycopg.Connection[tuple[object, ...]], sitting: int
) -> None:
    db.execute(
        "INSERT INTO sitting (term, number, title) VALUES (10, %s, 'test') ON CONFLICT DO NOTHING", (sitting,)
    )
    cached = len(list((RAW_DIR / f"term10/votings/{sitting}").glob("*.json")))

    first = load_votings(db, RAW_DIR, 10, sitting)
    second = load_votings(db, RAW_DIR, 10, sitting)

    assert first.failed == {}
    assert first.votings == cached
    assert second == first
    # the API's own totals agree with the stored votes
    mismatched = db.execute(
        "SELECT voting_number FROM voting v WHERE term = 10 AND sitting = %s AND (yes, no, abstain) <>"
        " (SELECT count(*) FILTER (WHERE vote = 'YES'), count(*) FILTER (WHERE vote = 'NO'),"
        "  count(*) FILTER (WHERE vote = 'ABSTAIN') FROM vote x"
        "  WHERE x.term = v.term AND x.sitting = v.sitting AND x.voting_number = v.voting_number)",
        (sitting,),
    ).fetchall()
    assert mismatched == []


def test_cached_prints_load_completely_and_twice_the_same() -> None:
    from sejm.db.prints import load_prints

    path = RAW_DIR / "term10/prints.json"
    if not path.exists():
        pytest.skip("no data/raw/term10/prints.json")
    listing: JSON = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(listing, list)
    # every number of a top-level or additional print, cleaned of whitespace; the source repeats some
    distinct: set[str] = set()
    for entry in listing:
        assert isinstance(entry, dict)
        children = entry.get("additionalPrints") or []
        assert isinstance(children, list)
        for item in [entry, *children]:
            assert isinstance(item, dict)
            number = item["number"]
            assert isinstance(number, str)
            distinct.add(re.sub(r"\s+", "", number))

    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        with psycopg.connect(url) as db:
            first = load_prints(db, 10, listing)
            rows = db.execute("SELECT count(*) FROM print WHERE term = 10").fetchone()
            second = load_prints(db, 10, listing)

    assert first.failed == []
    assert first.added == len(distinct)
    assert first.prints == len(distinct)
    assert rows == (len(distinct),)
    assert second.failed == []
    assert (second.added, second.updated) == (0, 0)
    assert second.prints == first.prints
    assert second.duplicates == first.duplicates
