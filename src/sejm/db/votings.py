"""Votings into the database, and the club history (mp_club_membership) rebuilt from votes.

The contract is defined by tests/db/test_votings.py. Decisions: docs/decyzje.md (2026-12-19).
"""

import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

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


@dataclass
class _Period:
    club: str
    start: date | None  # None: no start (before the first vote)
    end: date | None  # None: still lasts
    source: str


def rebuild_memberships(conn: Conn, term: int, snapshot: dict[int, str], as_of: date) -> int:
    """Replace the term's club periods with ones rebuilt from votes and the MP list snapshot."""
    rows = conn.execute(
        "SELECT v.mp_id, (t.voted_at AT TIME ZONE 'Europe/Warsaw')::date, v.club_id"
        " FROM vote v JOIN voting t USING (term, sitting, voting_number)"
        " WHERE v.term = %s ORDER BY v.mp_id, t.voted_at, t.sitting, t.voting_number",
        (term,),
    ).fetchall()
    # Club of each MP on each voting day: the last vote of the day wins (dicts keep insertion order).
    days: dict[int, dict[date, str]] = {}
    for mp_id, day, club in rows:
        assert isinstance(mp_id, int) and isinstance(day, date) and isinstance(club, str)
        days.setdefault(mp_id, {})[day] = club

    known_mps = {r[0] for r in conn.execute("SELECT id FROM mp WHERE term = %s", (term,)).fetchall()}
    periods: dict[int, list[_Period]] = {mp_id: _from_votes(by_day) for mp_id, by_day in days.items()}
    for mp_id, club in snapshot.items():
        if mp_id not in known_mps:
            log.warning("term %d: MP %d from the MP list is not in the mp table", term, mp_id)
            continue
        _apply_snapshot(periods.setdefault(mp_id, []), max(days.get(mp_id, {}), default=None), club, as_of)

    with conn.transaction():
        conn.execute("DELETE FROM mp_club_membership WHERE term = %s", (term,))
        flat = [(mp_id, p) for mp_id, ps in sorted(periods.items()) for p in ps]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO club (term, id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                [(term, club) for club in sorted({p.club for _, p in flat})],
            )
            cur.executemany(
                "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source)"
                " VALUES (%s, %s, %s, daterange(%s::date, %s::date, '[)'), %s)",
                [(term, mp_id, p.club, p.start, p.end, p.source) for mp_id, p in flat],
            )
    return len(flat)


def _from_votes(by_day: dict[date, str]) -> list[_Period]:
    """Consecutive voting days in one club make a period; a change starts on its first day."""
    periods: list[_Period] = []
    for day, club in sorted(by_day.items()):
        if periods and periods[-1].club == club:
            continue
        if periods:
            periods[-1].end = day
        periods.append(_Period(club=club, start=day if periods else None, end=None, source="votes"))
    return periods


def _apply_snapshot(periods: list[_Period], last_vote: date | None, club: str, as_of: date) -> None:
    """Add the club from the MP list when it is newer than the last vote and says something new."""
    if not periods:
        periods.append(_Period(club=club, start=None, end=None, source="snapshot"))
    elif periods[-1].club != club and last_vote is not None and as_of > last_vote:
        periods[-1].end = as_of
        periods.append(_Period(club=club, start=as_of, end=None, source="snapshot"))
