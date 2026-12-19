"""Votings into the database, and the club history rebuilt from votes and the MP list.

Contract under test (sejm.db.votings):
- load_votings(conn, raw_dir, term, sitting) -> VotingLoad(sitting, votings, votes, failed)
    reads every cached <raw_dir>/term{term}/votings/{sitting}/{n}.json, in number order
    - the sitting must be loaded first, otherwise ValueError
    - voting row from the answer; API date has no zone: Warsaw local time
    - voting_print from print_numbers() over title, topic and description
    - vote rows keep the club given with each vote; a club not in the club table is added (name NULL)
    - a voting is replaced as a whole (its old votes and prints removed)
    - a voting with a vote of an MP not in the mp table, or a vote without a club, is skipped and
      recorded in failed {number: reason}: a voting with missing votes would distort counts
- current_clubs(mps_json) -> {mp_id: club}: active MPs only (an expired mandate keeps a stale club)
- rebuild_memberships(conn, term, snapshot, as_of) -> int: replaces mp_club_membership of the term
    - from votes: the club on a day is the club of the MP's last vote that day (Warsaw date);
      consecutive days in the same club make one period; a change is dated to the first day of
      voting in the new club; the first period has no start, the last no end (source 'votes')
    - from the snapshot (MP list on as_of): if it names a different club than the last vote and
      as_of is after the last vote day, the last period ends at as_of and a 'snapshot' period
      starts there; an MP with no votes gets one open 'snapshot' period; an older snapshot is ignored
    - returns the number of periods
- load_cache also loads every cached sitting's votings and rebuilds the memberships, with the
  MP list file's modification date as as_of
"""

import json
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest

from sejm.db.load import load_mps, load_sittings
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.db.votings import VotingLoad, current_clubs, load_votings, rebuild_memberships
from sejm.jsontypes import JSON

from .conftest import temp_database

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
VOTINGS = "term10/votings/69"
WARSAW = ZoneInfo("Europe/Warsaw")


def mp(id_: int, club: str, *, active: bool = True) -> JSON:
    return {
        "id": id_,
        "firstName": f"Imię{id_}",
        "lastName": f"Nazwisko{id_}",
        "firstLastName": f"Imię{id_} Nazwisko{id_}",
        "active": active,
        "club": club,
    }


def voting(n: int, when: str, votes: list[JSON], **fields: JSON) -> JSON:
    return {
        "term": 10,
        "sitting": 69,
        "sittingDay": 1,
        "votingNumber": n,
        "date": when,
        "title": "Pkt. 1 Sprawozdanie Komisji (druki nr 3138 i 3329)",
        "topic": "głosowanie nad całością projektu.",
        "kind": "ELECTRONIC",
        "majorityType": "SIMPLE_MAJORITY",
        "majorityVotes": 2,
        "yes": 2,
        "no": 1,
        "abstain": 0,
        "notParticipating": 0,
        "totalVoted": 3,
        "present": 0,
        "votes": votes,
        **fields,
    }


def vote(mp_id: int, club: str, value: str = "YES") -> JSON:
    return {"MP": mp_id, "club": club, "vote": value, "firstName": "x", "lastName": "y"}


def write_voting(raw_dir: Path, data: JSON) -> None:
    assert isinstance(data, dict)
    (raw_dir / VOTINGS).mkdir(parents=True, exist_ok=True)
    (raw_dir / VOTINGS / f"{data['votingNumber']}.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    with psycopg.connect(database_url) as conn:
        load_mps(conn, 10, [mp(1, "A"), mp(2, "A"), mp(3, "B")])
        load_sittings(conn, 10, [{"number": 69, "title": "69. Posiedzenie Sejmu RP"}])
        yield conn
        conn.rollback()


def rows(db: Conn, query: str, *params: object) -> list[tuple[object, ...]]:
    return db.execute(query, params).fetchall()  # pyright: ignore[reportArgumentType]


# --- load_votings ---


def test_voting_votes_and_prints_are_stored(db: Conn, tmp_path: Path) -> None:
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [vote(1, "A"), vote(2, "A", "NO"), vote(3, "B")]))

    result = load_votings(db, tmp_path, 10, 69)

    assert result == VotingLoad(sitting=69, votings=1, votes=3, failed={})
    assert rows(db, "SELECT voted_at, kind, majority_votes, yes, no, present FROM voting") == [
        (datetime(2026, 11, 17, 9, 18, 9, tzinfo=UTC), "ELECTRONIC", 2, 2, 1, 0)  # 10:18 in Warsaw
    ]
    assert rows(db, "SELECT mp_id, club_id, vote FROM vote ORDER BY mp_id") == [
        (1, "A", "YES"),
        (2, "A", "NO"),
        (3, "B", "YES"),
    ]
    assert rows(db, "SELECT print_number FROM voting_print ORDER BY print_number") == [("3138",), ("3329",)]


def test_prints_come_from_title_topic_and_description(db: Conn, tmp_path: Path) -> None:
    write_voting(
        tmp_path,
        voting(
            1,
            "2026-11-17T10:18:09",
            [vote(1, "A")],
            title="Głosowanie proceduralne dotyczące druku 3295 (półprzewodniki)",
            topic="wniosek z druku nr 3296.",
            description="w sprawie sprawozdania z druku nr 3297.",
        ),
    )

    load_votings(db, tmp_path, 10, 69)

    assert rows(db, "SELECT print_number FROM voting_print ORDER BY print_number") == [
        ("3295",),
        ("3296",),
        ("3297",),
    ]


def test_club_known_only_from_votes_is_added(db: Conn, tmp_path: Path) -> None:
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [vote(1, "niez.")]))

    load_votings(db, tmp_path, 10, 69)

    assert rows(db, "SELECT name FROM club WHERE term = 10 AND id = 'niez.'") == [(None,)]


def test_reloaded_voting_is_replaced_as_a_whole(db: Conn, tmp_path: Path) -> None:
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [vote(1, "A"), vote(2, "A")]))
    load_votings(db, tmp_path, 10, 69)
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [vote(1, "A")], title="Wniosek o przerwę"))

    again = load_votings(db, tmp_path, 10, 69)

    assert again.votes == 1
    assert rows(db, "SELECT count(*) FROM vote") == [(1,)]
    assert rows(db, "SELECT count(*) FROM voting_print") == [(0,)]


def test_voting_with_an_unknown_mp_is_skipped_whole(db: Conn, tmp_path: Path) -> None:
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [vote(1, "A"), vote(999, "A")]))
    write_voting(tmp_path, voting(2, "2026-11-17T10:20:00", [vote(1, "A")]))

    result = load_votings(db, tmp_path, 10, 69)

    assert list(result.failed) == [1]
    assert "999" in result.failed[1]
    assert result.votings == 1
    assert rows(db, "SELECT voting_number FROM voting") == [(2,)]


def test_vote_without_a_club_skips_the_voting(db: Conn, tmp_path: Path) -> None:
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [{"MP": 1, "vote": "YES"}]))

    result = load_votings(db, tmp_path, 10, 69)

    assert list(result.failed) == [1]


def test_votings_of_a_sitting_not_loaded_are_a_clear_error(db: Conn, tmp_path: Path) -> None:
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [vote(1, "A")]))

    with pytest.raises(ValueError, match="70"):
        load_votings(db, tmp_path, 10, 70)


# --- current_clubs ---


def test_current_clubs_of_active_mps_only() -> None:
    mps: JSON = [mp(1, "A"), mp(2, "Polska2050-TD", active=False), {"id": 3}, "x"]

    assert current_clubs(mps) == {1: "A"}


# --- rebuild_memberships ---


def add_vote(db: Conn, n: int, when: datetime, mp_id: int, club: str) -> None:
    """One vote straight into the tables (one voting per call)."""
    db.execute("INSERT INTO club (term, id) VALUES (10, %s) ON CONFLICT DO NOTHING", (club,))
    db.execute(
        "INSERT INTO voting (term, sitting, voting_number, voted_at, title, kind)"
        " VALUES (10, 69, %s, %s, 'g', 'ELECTRONIC') ON CONFLICT DO NOTHING",
        (n, when),
    )
    db.execute(
        "INSERT INTO vote (term, sitting, voting_number, mp_id, club_id, vote)"
        " VALUES (10, 69, %s, %s, %s, 'YES')",
        (n, mp_id, club),
    )


def warsaw(day: str, hour: int = 12, minute: int = 0) -> datetime:
    """A moment in Warsaw local time (noon unless said otherwise)."""
    return datetime.combine(date.fromisoformat(day), time(hour, minute), tzinfo=WARSAW)


def periods(db: Conn, mp_id: int) -> list[tuple[object, ...]]:
    return rows(
        db,
        "SELECT club_id, lower(during), upper(during), source FROM mp_club_membership"
        " WHERE term = 10 AND mp_id = %s ORDER BY lower(during) NULLS FIRST",
        mp_id,
    )


def test_one_club_all_term_is_one_open_period(db: Conn) -> None:
    add_vote(db, 1, warsaw("2024-01-10"), 1, "A")
    add_vote(db, 2, warsaw("2025-06-10"), 1, "A")

    assert rebuild_memberships(db, 10, {}, date(2026, 12, 19)) == 1
    assert periods(db, 1) == [("A", None, None, "votes")]


def test_change_is_dated_to_the_first_day_in_the_new_club(db: Conn) -> None:
    add_vote(db, 1, warsaw("2024-01-10"), 1, "A")
    add_vote(db, 2, warsaw("2025-02-20"), 1, "A")
    add_vote(db, 3, warsaw("2025-03-05"), 1, "B")
    add_vote(db, 4, warsaw("2025-06-10"), 1, "B")

    rebuild_memberships(db, 10, {}, date(2026, 12, 19))

    assert periods(db, 1) == [
        ("A", None, date(2025, 3, 5), "votes"),
        ("B", date(2025, 3, 5), None, "votes"),
    ]


def test_coming_back_to_a_club_is_a_new_period(db: Conn) -> None:
    add_vote(db, 1, warsaw("2024-01-10"), 1, "A")
    add_vote(db, 2, warsaw("2024-05-10"), 1, "B")
    add_vote(db, 3, warsaw("2025-05-10"), 1, "A")

    rebuild_memberships(db, 10, {}, date(2026, 12, 19))

    assert [p[0] for p in periods(db, 1)] == ["A", "B", "A"]


def test_change_in_the_middle_of_a_day_gives_the_day_to_the_new_club(db: Conn) -> None:
    add_vote(db, 1, warsaw("2024-01-10"), 1, "A")
    add_vote(db, 2, warsaw("2025-03-05", 10), 1, "A")
    add_vote(db, 3, warsaw("2025-03-05", 15), 1, "B")

    rebuild_memberships(db, 10, {}, date(2026, 12, 19))

    assert periods(db, 1) == [
        ("A", None, date(2025, 3, 5), "votes"),
        ("B", date(2025, 3, 5), None, "votes"),
    ]


def test_vote_after_midnight_in_warsaw_counts_for_the_warsaw_day(db: Conn) -> None:
    add_vote(db, 1, warsaw("2024-01-10"), 1, "A")
    # 00:30 on 2025-03-05 in Warsaw is still 2025-03-04 in UTC
    add_vote(db, 2, datetime(2025, 3, 4, 23, 30, tzinfo=UTC), 1, "B")

    rebuild_memberships(db, 10, {}, date(2026, 12, 19))

    assert periods(db, 1)[1] == ("B", date(2025, 3, 5), None, "votes")


def test_newer_snapshot_with_another_club_closes_the_last_period(db: Conn) -> None:
    add_vote(db, 1, warsaw("2026-11-17"), 1, "A")

    rebuild_memberships(db, 10, {1: "B"}, date(2026, 12, 19))

    assert periods(db, 1) == [
        ("A", None, date(2026, 12, 19), "votes"),
        ("B", date(2026, 12, 19), None, "snapshot"),
    ]
    assert rows(db, "SELECT id FROM club WHERE term = 10 AND id = 'B'") == [("B",)]


def test_snapshot_agreeing_with_the_last_vote_adds_nothing(db: Conn) -> None:
    add_vote(db, 1, warsaw("2026-11-17"), 1, "A")

    rebuild_memberships(db, 10, {1: "A"}, date(2026, 12, 19))

    assert periods(db, 1) == [("A", None, None, "votes")]


def test_snapshot_older_than_the_last_vote_is_ignored(db: Conn) -> None:
    add_vote(db, 1, warsaw("2026-11-17"), 1, "A")

    rebuild_memberships(db, 10, {1: "B"}, date(2026, 11, 1))

    assert periods(db, 1) == [("A", None, None, "votes")]


def test_mp_without_votes_gets_the_snapshot_club(db: Conn) -> None:
    rebuild_memberships(db, 10, {3: "B"}, date(2026, 12, 19))

    assert periods(db, 3) == [("B", None, None, "snapshot")]


def test_rebuild_replaces_old_periods(db: Conn) -> None:
    add_vote(db, 1, warsaw("2024-01-10"), 1, "A")
    rebuild_memberships(db, 10, {}, date(2026, 12, 19))
    db.execute("INSERT INTO club (term, id) VALUES (10, 'B') ON CONFLICT DO NOTHING")
    db.execute("UPDATE vote SET club_id = 'B'")  # e.g. a corrected answer was loaded again

    assert rebuild_memberships(db, 10, {}, date(2026, 12, 19)) == 1
    assert periods(db, 1) == [("B", None, None, "votes")]


def test_statement_gets_the_club_of_its_day(db: Conn) -> None:
    add_vote(db, 1, warsaw("2024-01-10"), 1, "A")
    add_vote(db, 2, warsaw("2025-03-05"), 1, "B")
    rebuild_memberships(db, 10, {}, date(2026, 12, 19))
    db.execute(
        "INSERT INTO sitting_day (term, sitting, day) VALUES (10, 69, '2025-03-04'), (10, 69, '2025-03-05')"
    )
    for num, day in ((1, "2025-03-04"), (2, "2025-03-05")):
        db.execute(
            "INSERT INTO statement (term, sitting, day, num, speaker_label, mp_id, source_url)"
            " VALUES (10, 69, %s, %s, 'Poseł', 1, 'u')",
            (day, num),
        )

    assert rows(db, "SELECT num, club_id FROM statement_club ORDER BY num") == [(1, "A"), (2, "B")]


# --- load_cache ---


def test_load_cache_loads_votings_and_rebuilds_memberships(db: Conn, tmp_path: Path) -> None:
    from sejm.db.load import load_cache

    term_dir = tmp_path / "term10"
    term_dir.mkdir()
    (term_dir / "MP.json").write_text(json.dumps([mp(1, "B"), mp(2, "A"), mp(3, "B")]), encoding="utf-8")
    (term_dir / "proceedings.json").write_text(json.dumps([{"number": 69, "title": "69."}]), encoding="utf-8")
    snapshot_time = datetime(2026, 12, 19, 12, tzinfo=UTC).timestamp()
    os.utime(term_dir / "MP.json", (snapshot_time, snapshot_time))
    write_voting(tmp_path, voting(1, "2026-11-17T10:18:09", [vote(1, "A"), vote(2, "A"), vote(3, "B")]))

    result = load_cache(db, tmp_path, 10)

    assert result.votings == [VotingLoad(sitting=69, votings=1, votes=3, failed={})]
    assert result.memberships == 4  # 1: A then B (snapshot), 2: A, 3: B
    assert periods(db, 1) == [
        ("A", None, date(2026, 12, 19), "votes"),
        ("B", date(2026, 12, 19), None, "snapshot"),
    ]
