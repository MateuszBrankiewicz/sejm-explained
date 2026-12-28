"""Club history from votes and dated snapshots of the MP list. Throw-away database.

Contract under test (sejm.db.votings), on top of the rules in tests/db/test_votings.py:
- rebuild_memberships(conn, term, snapshot, as_of, earlier=()) -> int: `earlier` holds more snapshots,
  [(date, {mp_id: club})], in any order; (snapshot, as_of) is one more of them. Returns the number of all
  periods of the term
    - on a day with a vote of the MP the vote wins; snapshots before the MP's first vote are ignored
    - after the last vote: another club starts a period on the first date it was seen; later snapshots with
      the same club do not move that date
    - before a later vote: a snapshot counts only when the MP's next vote is in the same club, and then the
      change is dated to the snapshot; otherwise it is ignored
    - a snapshot on or before a vote day that the vote contradicts dates the change to the day after that
      vote, when the next observation confirms it (for an older snapshot: only after the last vote)
    - no votes: the first snapshot gives a period without a start, later ones can change the club
    - an MP missing from a snapshot (inactive) says nothing about the club
    - source tells what dated the start: 'snapshot' or 'votes'; for the first period (no start) it is
      'votes' when the MP has any vote
    - an MP not in the mp table is skipped with a warning
    - writes only differences: a period that did not change keeps its row; other terms are never touched
"""

import itertools
import logging
from collections.abc import Iterator, Sequence
from datetime import date

import psycopg
import pytest

from sejm.db.load import load_mps, load_sittings
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.db.votings import rebuild_memberships

from .conftest import temp_database
from .test_votings import Conn, add_vote, mp, periods, rows, warsaw

pytestmark = pytest.mark.db

Period = tuple[str, str | None, str | None, str]  # club, from, to, source


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """MPs 1, 2 and 3, one sitting; rolled back after each test."""
    with psycopg.connect(database_url) as conn:
        conn.execute("SELECT 1")
        load_mps(conn, 10, [mp(1, "A"), mp(2, "A"), mp(3, "B")])
        load_sittings(conn, 10, [{"number": 69, "title": "69. Posiedzenie Sejmu RP"}])
        yield conn
        conn.rollback()


def day(month_day: str) -> date:
    return date.fromisoformat(f"2026-{month_day}")


def add_votes(db: Conn, mp_id: int, *votes: tuple[str, str]) -> None:
    """One voting on each (day, club); numbers continue from the votings already there."""
    [(last,)] = rows(db, "SELECT coalesce(max(voting_number), 0) FROM voting")
    assert isinstance(last, int)
    for number, (when, club) in enumerate(votes, start=last + 1):
        add_vote(db, number, warsaw(f"2026-{when}"), mp_id, club)


def rebuild(db: Conn, snapshots: Sequence[tuple[str, dict[int, str]]]) -> int:
    """The last snapshot is the current MP list, the others are earlier ones."""
    if not snapshots:
        return rebuild_memberships(db, 10, {}, day("12-27"))
    *earlier, (as_of, current) = snapshots
    return rebuild_memberships(db, 10, current, day(as_of), [(day(d), clubs) for d, clubs in earlier])


def history(db: Conn, mp_id: int = 1) -> list[Period]:
    """Periods with dates written as "03-10"."""

    def short(value: object) -> str | None:
        return value.strftime("%m-%d") if isinstance(value, date) else None

    return [(str(club), short(a), short(b), str(source)) for club, a, b, source in periods(db, mp_id)]


def versions(db: Conn, term: int = 10) -> dict[tuple[object, object], tuple[object, ...]]:
    """Physical identity of each row: an unchanged row that was written again gets a new ctid / xmin."""
    return {
        (r[0], r[1]): r[2:]
        for r in rows(
            db,
            "SELECT mp_id, club_id || during::text, xmin::text, ctid::text"
            " FROM mp_club_membership WHERE term = %s",
            term,
        )
    }


# --- one MP: votes and snapshots -> periods ---

OPEN_A: list[Period] = [("A", None, None, "votes")]


@pytest.mark.parametrize(
    ("votes", "snapshots", "expected"),
    [
        pytest.param(
            [("03-01", "A")],
            [("03-10", "B"), ("03-20", "B"), ("04-10", "B")],
            [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")],
            id="later snapshots do not move the change",
        ),
        pytest.param(
            [("03-01", "A")],
            [("03-10", "A"), ("03-20", "A")],
            OPEN_A,
            id="snapshots in the club of the last vote add nothing",
        ),
        pytest.param(
            [("03-01", "A")],
            [("03-10", "B"), ("03-20", "A"), ("04-10", "B")],
            [
                ("A", None, "03-10", "votes"),
                ("B", "03-10", "03-20", "snapshot"),
                ("A", "03-20", "04-10", "snapshot"),
                ("B", "04-10", None, "snapshot"),
            ],
            id="there and back again after the last vote",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-10", "B")],
            [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")],
            id="confirmed by the next vote: dated to the snapshot",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-05", "A"), ("03-10", "B"), ("03-20", "B"), ("04-10", "B")],
            [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")],
            id="confirmed: the first of several snapshots",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "A")],
            [("03-10", "B")],
            OPEN_A,
            id="contradicted by the next vote",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "C")],
            [("03-10", "B")],
            [("A", None, "04-01", "votes"), ("C", "04-01", None, "votes")],
            id="next vote in a third club",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "C")],
            [("03-10", "B"), ("03-20", "C")],
            [("A", None, "03-20", "votes"), ("C", "03-20", None, "snapshot")],
            id="only the confirmed one of two snapshots counts",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "A"), ("05-01", "B")],
            [("03-10", "B")],
            [("A", None, "05-01", "votes"), ("B", "05-01", None, "votes")],
            id="only the next vote confirms, not a later one",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-10", "B"), ("03-20", "A")],
            [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")],
            id="contradicted snapshot does not cancel a confirmed one",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B"), ("05-01", "A")],
            [("03-10", "B")],
            [
                ("A", None, "03-10", "votes"),
                ("B", "03-10", "05-01", "snapshot"),
                ("A", "05-01", None, "votes"),
            ],
            id="each change has the source that dated it",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-10", "B"), ("05-01", "C"), ("05-10", "C")],
            [
                ("A", None, "03-10", "votes"),
                ("B", "03-10", "05-01", "snapshot"),
                ("C", "05-01", None, "snapshot"),
            ],
            id="one change before and one after the last vote",
        ),
        pytest.param(
            [("03-01", "A")],
            [("03-01", "B")],
            OPEN_A,
            id="vote wins on the day of the last vote",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-01", "B")],
            [("A", None, "03-02", "votes"), ("B", "03-02", None, "snapshot")],
            id="vote wins on the same day, the next vote confirms the snapshot from the day after",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("04-01", "B")],
            [("A", None, "04-01", "votes"), ("B", "04-01", None, "votes")],
            id="vote and snapshot agree on the day of the change",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-01", "B"), ("03-10", "A")],
            [("A", None, "04-01", "votes"), ("B", "04-01", None, "votes")],
            id="snapshot of a vote day contradicted by the next snapshot does not count",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-01", "B"), ("03-10", "A"), ("03-20", "B")],
            [("A", None, "03-20", "votes"), ("B", "03-20", None, "snapshot")],
            id="snapshot of a vote day contradicted, a later one confirmed",
        ),
        pytest.param(
            [("03-01", "A"), ("04-01", "B")],
            [("03-01", "B"), ("03-10", "B")],
            [("A", None, "03-02", "votes"), ("B", "03-02", None, "snapshot")],
            id="snapshot of a vote day confirmed by the next snapshot and vote",
        ),
        pytest.param(
            [("03-01", "A"), ("03-02", "B")],
            [("03-01", "B")],
            [("A", None, "03-02", "votes"), ("B", "03-02", None, "votes")],
            id="votes on two days in a row: the vote dates the change",
        ),
        pytest.param(
            [("03-01", "A")],
            [("03-01", "B"), ("03-15", "B")],
            [("A", None, "03-02", "votes"), ("B", "03-02", None, "snapshot")],
            id="seen on the day of the last vote and confirmed later: from the day after",
        ),
        pytest.param(
            [("02-01", "A"), ("03-01", "A")],
            [("02-10", "B"), ("03-15", "B")],
            [("A", None, "03-02", "votes"), ("B", "03-02", None, "snapshot")],
            id="contradicted by the last vote but still in the list: from the day after",
        ),
        pytest.param(
            [("02-01", "A"), ("03-01", "A")],
            [("02-10", "B"), ("03-15", "C")],
            [("A", None, "03-15", "votes"), ("C", "03-15", None, "snapshot")],
            id="contradicted, then a third club: from the day it was seen",
        ),
        pytest.param(
            [("02-01", "A"), ("03-01", "A")],
            [("02-10", "B"), ("02-20", "A"), ("03-15", "B")],
            [("A", None, "03-15", "votes"), ("B", "03-15", None, "snapshot")],
            id="only the newest snapshot before the last vote matters",
        ),
        pytest.param(
            [("03-01", "A")],
            [("02-01", "B"), ("02-10", "A")],
            OPEN_A,
            id="snapshots before the first vote add no period",
        ),
        pytest.param(
            [],
            [("03-10", "B"), ("03-20", "B")],
            [("B", None, None, "snapshot")],
            id="no votes: one open period",
        ),
        pytest.param(
            [],
            [("03-10", "B"), ("03-20", "B"), ("04-01", "C"), ("04-10", "C"), ("05-01", "B")],
            [
                ("B", None, "04-01", "snapshot"),
                ("C", "04-01", "05-01", "snapshot"),
                ("B", "05-01", None, "snapshot"),
            ],
            id="no votes: later snapshots change the club",
        ),
    ],
)
def test_periods_of_one_mp(
    db: Conn, votes: list[tuple[str, str]], snapshots: list[tuple[str, str]], expected: list[Period]
) -> None:
    add_votes(db, 1, *votes)
    dated = [(when, {1: club}) for when, club in snapshots]

    assert rebuild(db, dated) == len(expected)
    assert history(db) == expected

    # The same when the current list says nothing about the MP and all snapshots are earlier ones.
    assert rebuild(db, [*dated, ("12-27", {})]) == len(expected)
    assert history(db) == expected


def test_change_stays_in_place_from_the_first_snapshot_to_the_vote_that_confirms_it(db: Conn) -> None:
    changed: list[Period] = [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")]
    add_votes(db, 1, ("03-01", "A"))
    seen = [("03-10", {1: "B"})]

    rebuild(db, seen)
    assert history(db) == changed
    rebuild(db, [*seen, ("03-20", {1: "B"})])  # downloaded again
    assert history(db) == changed
    add_votes(db, 1, ("04-01", "B"))
    rebuild(db, [*seen, ("04-10", {1: "B"})])
    assert history(db) == changed


def test_later_downloads_without_a_new_version_do_not_move_the_change(db: Conn) -> None:
    # An equal download writes no version: only the date of the current list grows.
    add_votes(db, 1, ("02-01", "A"), ("03-10", "A"))

    for first_seen in ("02-10", "03-10"):
        for current in ("03-11", "03-15", "04-20"):
            rebuild(db, [(first_seen, {1: "B"}), (current, {1: "B"})])
            assert history(db) == [("A", None, "03-11", "votes"), ("B", "03-11", None, "snapshot")]


def test_mp_missing_from_a_later_snapshot_keeps_the_club(db: Conn) -> None:
    add_votes(db, 1, ("03-01", "A"))

    rebuild(db, [("03-10", {1: "B", 3: "B"}), ("04-01", {2: "A"}), ("05-01", {2: "A"})])

    assert history(db, 1) == [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")]
    assert history(db, 3) == [("B", None, None, "snapshot")]


def test_snapshots_in_any_order_give_the_same_periods(db: Conn) -> None:
    add_votes(db, 1, ("03-01", "A"), ("04-01", "B"))
    snapshots = [
        ("03-10", {1: "B", 3: "B"}),
        ("03-20", {1: "B", 3: "C"}),
        ("05-01", {1: "C", 3: "C"}),
        ("05-10", {1: "C", 3: "B"}),
    ]

    for order in itertools.permutations(snapshots):  # also with the newest one not being the current list
        assert rebuild(db, order) == 6
        assert history(db, 1) == [
            ("A", None, "03-10", "votes"),
            ("B", "03-10", "05-01", "snapshot"),
            ("C", "05-01", None, "snapshot"),
        ]
        assert history(db, 3) == [
            ("B", None, "03-20", "snapshot"),
            ("C", "03-20", "05-10", "snapshot"),
            ("B", "05-10", None, "snapshot"),
        ]


def test_votes_of_other_mps_do_not_matter(db: Conn) -> None:
    add_votes(db, 1, ("03-01", "A"))
    add_votes(db, 2, ("03-01", "A"), ("03-10", "A"), ("04-01", "A"))

    rebuild(db, [("03-10", {1: "B", 2: "B"}), ("03-20", {1: "B", 2: "B"})])

    assert history(db, 1) == [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")]
    assert history(db, 2) == OPEN_A


def test_vote_after_midnight_in_warsaw_wins_over_the_snapshot_of_that_day(db: Conn) -> None:
    add_vote(db, 1, warsaw("2026-03-10", 0, 30), 1, "A")  # still 2026-03-09 in UTC

    rebuild(db, [("03-10", {1: "B"})])

    assert history(db) == OPEN_A


def test_unknown_mp_in_an_earlier_snapshot_is_skipped_with_a_warning(
    db: Conn, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert rebuild(db, [("03-10", {4711: "A", 3: "B"}), ("03-20", {3: "B"})]) == 1

    assert "4711" in caplog.text
    assert history(db, 3) == [("B", None, None, "snapshot")]


# --- writing only differences ---


def prepare_three_mps(db: Conn) -> list[tuple[str, dict[int, str]]]:
    add_votes(db, 1, ("03-01", "A"), ("04-01", "B"))
    add_votes(db, 2, ("03-01", "A"))
    return [("03-10", {1: "B", 2: "A", 3: "B"}), ("04-10", {1: "B", 2: "C", 3: "B"})]


def test_second_rebuild_writes_no_row(db: Conn) -> None:
    snapshots = prepare_three_mps(db)
    assert rebuild(db, snapshots) == 5
    before = versions(db)

    assert rebuild(db, snapshots) == 5  # all periods, not only the written ones

    assert len(before) == 5
    assert versions(db) == before


def test_change_of_one_mp_does_not_touch_the_rows_of_the_others(db: Conn) -> None:
    snapshots = prepare_three_mps(db)
    rebuild(db, snapshots)
    before = versions(db)

    assert rebuild(db, [*snapshots, ("05-01", {1: "B", 2: "C", 3: "C"})]) == 6

    after = versions(db)
    untouched = {key: row for key, row in before.items() if key[0] in (1, 2)}
    assert len(untouched) == 4
    assert {key: row for key, row in after.items() if key[0] in (1, 2)} == untouched
    assert history(db, 3) == [("B", None, "05-01", "snapshot"), ("C", "05-01", None, "snapshot")]


def test_moved_change_is_updated_in_both_directions(db: Conn) -> None:
    add_votes(db, 1, ("03-01", "A"), ("04-01", "B"))
    by_votes: list[Period] = [("A", None, "04-01", "votes"), ("B", "04-01", None, "votes")]
    by_snapshot: list[Period] = [("A", None, "03-10", "votes"), ("B", "03-10", None, "snapshot")]

    rebuild(db, [])
    assert history(db) == by_votes
    rebuild(db, [("03-10", {1: "B"})])
    assert history(db) == by_snapshot
    rebuild(db, [])
    assert history(db) == by_votes


def test_source_alone_is_updated(db: Conn) -> None:
    rebuild(db, [("03-10", {1: "A"})])
    assert history(db) == [("A", None, None, "snapshot")]

    add_votes(db, 1, ("04-01", "A"))
    rebuild(db, [("03-10", {1: "A"})])

    assert history(db) == OPEN_A


def test_club_alone_is_updated(db: Conn) -> None:
    rebuild(db, [("03-10", {3: "B"})])

    rebuild(db, [("03-10", {3: "C"})])  # the same dates and source

    assert history(db, 3) == [("C", None, None, "snapshot")]


def test_period_that_is_no_longer_there_is_removed(db: Conn) -> None:
    add_votes(db, 1, ("03-01", "A"))
    assert rebuild(db, [("03-10", {1: "B", 3: "B"})]) == 3

    add_votes(db, 1, ("04-01", "A"))  # contradicts the snapshot
    assert rebuild(db, [("03-10", {1: "B"})]) == 1

    assert history(db, 1) == OPEN_A
    assert history(db, 3) == []


def test_other_terms_are_never_touched(db: Conn) -> None:
    load_mps(db, 9, [mp(1, "A")])
    rebuild_memberships(db, 9, {1: "Z"}, day("03-10"))
    before = versions(db, 9)

    assert rebuild(db, [("03-10", {1: "Z", 3: "B"})]) == 2
    assert rebuild(db, [("03-10", {3: "B"})]) == 1  # the same period of MP 1 is removed, in term 10 only

    assert len(before) == 1
    assert versions(db, 9) == before
