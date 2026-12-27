"""Votings into the database, and the club history (mp_club_membership) from votes and MP snapshots.

The contract is defined by tests/db/test_votings.py and tests/db/test_memberships.py.
Decisions: docs/decyzje.md (2026-12-19).
"""

import itertools
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from psycopg.rows import args_row

from sejm.db.common import Conn, entries, int_field, local_time, read_json, sitting_exists, str_field
from sejm.ingest.votings import print_numbers
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class VotingLoad:
    sitting: int
    votings: int
    votes: int
    failed: dict[int, str]  # voting number -> why it was skipped


# --- votings ---


def load_votings(conn: Conn, raw_dir: Path, term: int, sitting: int) -> VotingLoad:
    """Load every cached voting of a sitting; a voting that cannot be loaded whole is skipped."""
    if not sitting_exists(conn, term, sitting):
        raise ValueError(f"sitting {sitting} of term {term} is not in the database: load the sittings first")
    directory = raw_dir / f"term{term}/votings/{sitting}"
    files = sorted((int(p.stem), p) for p in directory.glob("*.json") if p.stem.isdigit())
    known_mps = {r[0] for r in conn.execute("SELECT id FROM mp WHERE term = %s", (term,)).fetchall()}

    failed: dict[int, str] = {}
    votings = votes = 0
    with conn.transaction():
        for number, path in files:
            data = read_json(path)
            problem = _problem(data, known_mps)
            if problem is not None:
                failed[number] = problem
                log.warning("sitting %d, voting %d skipped: %s", sitting, number, problem)
                continue
            assert isinstance(data, dict)
            votes += _store_voting(conn, term, sitting, number, data)
            votings += 1
    return VotingLoad(sitting=sitting, votings=votings, votes=votes, failed=failed)


def _problem(data: JSON, known_mps: set[object]) -> str | None:
    """Why a voting cannot be stored whole, or None."""
    if not isinstance(data, dict):
        return "answer is not an object"
    if (
        local_time(data, "date") is None
        or str_field(data, "title") is None
        or str_field(data, "kind") is None
    ):
        return "date, title or kind missing"
    if not isinstance(data.get("votes"), list):
        return "no votes list"
    for v in entries(data.get("votes")):
        mp_id = int_field(v, "MP")
        if mp_id is None or str_field(v, "vote") is None:
            return f"malformed vote {v!r}"
        if mp_id not in known_mps:
            return f"MP {mp_id} is not in the mp table"
        if not str_field(v, "club"):
            return f"vote of MP {mp_id} has no club"
    return None


def _store_voting(conn: Conn, term: int, sitting: int, number: int, d: dict[str, JSON]) -> int:
    """Replace one voting with its prints and votes; returns the number of votes."""
    key = (term, sitting, number)
    conn.execute(
        "INSERT INTO voting (term, sitting, voting_number, sitting_day, voted_at, title, topic, description,"
        " kind, majority_type, majority_votes, yes, no, abstain, not_participating, total_voted, present)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (term, sitting, voting_number) DO UPDATE SET sitting_day = EXCLUDED.sitting_day,"
        " voted_at = EXCLUDED.voted_at, title = EXCLUDED.title, topic = EXCLUDED.topic,"
        " description = EXCLUDED.description, kind = EXCLUDED.kind, majority_type = EXCLUDED.majority_type,"
        " majority_votes = EXCLUDED.majority_votes, yes = EXCLUDED.yes, no = EXCLUDED.no,"
        " abstain = EXCLUDED.abstain, not_participating = EXCLUDED.not_participating,"
        " total_voted = EXCLUDED.total_voted, present = EXCLUDED.present",
        (
            *key,
            int_field(d, "sittingDay"),
            local_time(d, "date"),
            str_field(d, "title"),
            str_field(d, "topic"),
            str_field(d, "description"),
            str_field(d, "kind"),
            str_field(d, "majorityType"),
            int_field(d, "majorityVotes"),
            int_field(d, "yes"),
            int_field(d, "no"),
            int_field(d, "abstain"),
            int_field(d, "notParticipating"),
            int_field(d, "totalVoted"),
            int_field(d, "present"),
        ),
    )
    where = "WHERE term = %s AND sitting = %s AND voting_number = %s"
    conn.execute(f"DELETE FROM voting_print {where}", key)
    conn.execute(f"DELETE FROM vote {where}", key)

    text = " ".join(t for t in (str_field(d, k) for k in ("title", "topic", "description")) if t)
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO voting_print (term, sitting, voting_number, print_number) VALUES (%s, %s, %s, %s)",
            [(*key, p) for p in print_numbers(text)],
        )
        votes = [
            (int_field(v, "MP"), str_field(v, "club"), str_field(v, "vote")) for v in entries(d.get("votes"))
        ]
        cur.executemany(
            "INSERT INTO club (term, id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [(term, club) for club in sorted({c for _, c, _ in votes if c})],
        )
        cur.executemany(
            "INSERT INTO vote (term, sitting, voting_number, mp_id, club_id, vote)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            [(*key, mp_id, club, value) for mp_id, club, value in votes],
        )
    return len(votes)


# --- club history ---


def current_clubs(mps_json: JSON) -> dict[int, str]:
    """Club of each active MP in the term{term}/MP answer (an expired mandate keeps a stale club)."""
    clubs: dict[int, str] = {}
    for entry in entries(mps_json):
        mp_id, club = int_field(entry, "id"), str_field(entry, "club")
        if mp_id is not None and club and entry.get("active") is True:
            clubs[mp_id] = club
    return clubs


@dataclass(frozen=True)
class _Period:
    club: str
    start: date | None  # None: no start (open at the beginning of the term)
    end: date | None  # None: still lasts
    source: str


def rebuild_memberships(
    conn: Conn,
    term: int,
    snapshot: dict[int, str],
    as_of: date,
    earlier: Sequence[tuple[date, dict[int, str]]] = (),
) -> int:
    """Reconcile the term's club periods from votes and dated MP list snapshots, writing only differences."""
    rows = conn.execute(
        "SELECT v.mp_id, (t.voted_at AT TIME ZONE 'Europe/Warsaw')::date, v.club_id"
        " FROM vote v JOIN voting t USING (term, sitting, voting_number)"
        " WHERE v.term = %s ORDER BY v.mp_id, t.voted_at, t.sitting, t.voting_number",
        (term,),
    ).fetchall()
    # Club of each MP on each voting day: the last vote of the day wins (dicts keep insertion order).
    votes_by_mp: dict[int, dict[date, str]] = {}
    for mp_id, day, club in rows:
        assert isinstance(mp_id, int) and isinstance(day, date) and isinstance(club, str)
        votes_by_mp.setdefault(mp_id, {})[day] = club

    known_mps = {r[0] for r in conn.execute("SELECT id FROM mp WHERE term = %s", (term,)).fetchall()}
    snapshots_by_mp: dict[int, dict[date, str]] = {}
    unknown_mps: set[int] = set()
    for snap_day, clubs in (*earlier, (as_of, snapshot)):
        for mp_id, club in clubs.items():
            if mp_id not in known_mps:
                unknown_mps.add(mp_id)
                continue
            snapshots_by_mp.setdefault(mp_id, {})[snap_day] = club
    for mp_id in sorted(unknown_mps):
        log.warning("term %d: MP %d from the MP list is not in the mp table", term, mp_id)

    desired: set[tuple[int, _Period]] = {
        (mp_id, period)
        for mp_id in votes_by_mp.keys() | snapshots_by_mp.keys()
        for period in _periods_for_mp(votes_by_mp.get(mp_id, {}), snapshots_by_mp.get(mp_id, {}))
    }

    with conn.transaction():
        existing = _load_existing_memberships(conn, term)
        to_delete = sorted(existing - desired, key=_membership_sort_key)
        to_insert = sorted(desired - existing, key=_membership_sort_key)
        with conn.cursor() as cur:
            if to_insert:
                existing_clubs = {
                    r[0] for r in cur.execute("SELECT id FROM club WHERE term = %s", (term,)).fetchall()
                }
                new_clubs = sorted({p.club for _, p in to_insert if p.club not in existing_clubs})
                if new_clubs:
                    cur.executemany(
                        "INSERT INTO club (term, id) VALUES (%s, %s)",
                        [(term, club) for club in new_clubs],
                    )
            if to_delete:
                # Delete changed/removed periods first so inserts never trip the non-overlap EXCLUDE check.
                cur.executemany(
                    "DELETE FROM mp_club_membership"
                    " WHERE term = %s AND mp_id = %s AND club_id = %s"
                    " AND during = daterange(%s::date, %s::date, '[)') AND source = %s",
                    [(term, mp_id, p.club, p.start, p.end, p.source) for mp_id, p in to_delete],
                )
            if to_insert:
                cur.executemany(
                    "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source)"
                    " VALUES (%s, %s, %s, daterange(%s::date, %s::date, '[)'), %s)",
                    [(term, mp_id, p.club, p.start, p.end, p.source) for mp_id, p in to_insert],
                )
    return len(desired)


def _existing_membership(
    mp_id: int, club_id: str, start: date | None, end: date | None, source: str
) -> tuple[int, _Period]:
    return mp_id, _Period(club=club_id, start=start, end=end, source=source)


def _load_existing_memberships(conn: Conn, term: int) -> set[tuple[int, _Period]]:
    with conn.cursor(row_factory=args_row(_existing_membership)) as cur:
        return set(
            cur.execute(
                "SELECT mp_id, club_id, lower(during), upper(during), source"
                " FROM mp_club_membership WHERE term = %s",
                (term,),
            ).fetchall()
        )


def _membership_sort_key(item: tuple[int, _Period]) -> tuple[int, date, str]:
    mp_id, p = item
    return mp_id, p.start or date.min, p.club


def _periods_for_mp(votes: dict[date, str], snapshots: dict[date, str]) -> list[_Period]:
    """Compute non-overlapping club periods for one MP from their voting days and dated snapshots."""
    sorted_snaps = sorted(snapshots.items())
    if not votes:
        return _periods_from_snapshots(sorted_snaps)

    sorted_votes = sorted(votes.items())
    initial_club = sorted_votes[0][1]
    changes: list[tuple[date, str, str]] = []

    for (prev_day, prev_club), (next_day, next_club) in itertools.pairwise(sorted_votes):
        if next_club == prev_club:
            continue
        change_day, source = _change_between_votes(prev_day, next_day, next_club, sorted_snaps)
        changes.append((change_day, next_club, source))

    last_day, last_club = sorted_votes[-1]
    changes.extend(_changes_after_last_vote(last_day, last_club, sorted_snaps))
    return _build_periods(initial_club, "votes", changes)


def _periods_from_snapshots(snapshots: list[tuple[date, str]]) -> list[_Period]:
    """When an MP has no votes, the first snapshot opens the history and later ones can change the club."""
    if not snapshots:
        return []
    initial_club = snapshots[0][1]
    changes: list[tuple[date, str, str]] = []
    current = initial_club
    for day, club in snapshots[1:]:
        if club != current:
            changes.append((day, club, "snapshot"))
            current = club
    return _build_periods(initial_club, "snapshot", changes)


def _change_between_votes(
    prev_day: date, next_day: date, new_club: str, snapshots: list[tuple[date, str]]
) -> tuple[date, str]:
    """Date a confirmed club change between two votes; a snapshot on prev_day shifts to prev_day + 1."""
    between = [(day, club) for day, club in snapshots if prev_day < day < next_day]
    # The vote wins on prev_day itself; the snapshot of that day counts from the next day, unless the next
    # snapshot says otherwise.
    day_after = prev_day + timedelta(days=1)
    seen_on_prev_day = dict(snapshots).get(prev_day) == new_club
    if seen_on_prev_day and day_after < next_day and (not between or between[0][1] == new_club):
        return day_after, "snapshot"
    for day, club in between:
        if club == new_club:
            return day, "snapshot"
    return next_day, "votes"


def _changes_after_last_vote(
    last_day: date, last_club: str, snapshots: list[tuple[date, str]]
) -> list[tuple[date, str, str]]:
    """Changes after the last vote; a club seen on or before last_day starts at last_day + 1."""
    after = [(day, club) for day, club in snapshots if day > last_day]
    if not after:
        return []

    prior = [club for day, club in snapshots if day <= last_day]
    changes: list[tuple[date, str, str]] = []
    current = last_club

    first_day, first_club = after[0]
    if first_club != current:
        # Equal downloads write no new version, so the first version showing the new club may lie on or
        # before the last vote day; anchoring to last_day + 1 keeps the change date from drifting forward.
        start = last_day + timedelta(days=1) if prior and prior[-1] == first_club else first_day
        changes.append((start, first_club, "snapshot"))
        current = first_club

    for day, club in after[1:]:
        if club != current:
            changes.append((day, club, "snapshot"))
            current = club
    return changes


def _build_periods(
    initial_club: str, initial_source: str, changes: list[tuple[date, str, str]]
) -> list[_Period]:
    starts: list[tuple[date | None, str, str]] = [(None, initial_club, initial_source), *changes]
    return [
        _Period(
            club=club,
            start=start,
            end=starts[i + 1][0] if i + 1 < len(starts) else None,
            source=source,
        )
        for i, (start, club, source) in enumerate(starts)
    ]
