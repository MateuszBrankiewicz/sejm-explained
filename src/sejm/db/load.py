"""Load the raw cache (data/raw) into the database: MPs, clubs, sittings, statements, votings, prints.

The contract is defined by tests/db/test_load.py and tests/db/test_mps.py.
Run: python -m sejm.db.load (make load).
Loading the same cache again is idempotent; MPs, clubs, prints, interpellations, chunks and club
memberships write only differences.
"""

import logging
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import psycopg
from psycopg.rows import args_row
from psycopg.types.json import Jsonb

from sejm.config import Settings
from sejm.db.chunks import ChunkLoad, rebuild_chunks, rebuild_interpellation_chunks
from sejm.db.common import Conn, entries, int_field, local_time, read_json, sitting_exists, str_field
from sejm.db.interpellations import InterpellationLoad, load_interpellations
from sejm.db.prints import PrintLoad, load_prints
from sejm.db.votings import VotingLoad, current_clubs, load_votings, rebuild_memberships
from sejm.ingest.statements import Statement, StatementParseError, parse_statement
from sejm.ingest.versions import read_versions
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MpLoad:
    total: int
    added: int
    updated: int


@dataclass(frozen=True)
class _MpRow:
    id: int
    first_name: str
    last_name: str
    full_name: str
    active: bool
    district_num: int | None
    district_name: str | None


@dataclass(frozen=True)
class DayLoad:
    day: date
    statements: int
    failed: dict[int, str]  # statement num -> why it was skipped


@dataclass(frozen=True)
class CacheLoad:
    mps: MpLoad
    sittings: int
    days: list[DayLoad]
    votings: list[VotingLoad]
    memberships: int  # club periods after the rebuild
    prints: PrintLoad | None
    interpellations: InterpellationLoad | None
    chunks: ChunkLoad
    interpellation_chunks: ChunkLoad


# --- MPs, clubs and sittings ---


def load_mps(conn: Conn, term: int, mps_json: JSON) -> MpLoad:
    """Load MPs from term{term}/MP, writing only added and changed rows; missing MPs stay with a warning."""
    parsed: dict[int, _MpRow] = {}
    if not isinstance(mps_json, list):
        log.warning("term %d: MP list is not a list (%s)", term, type(mps_json).__name__)
    else:
        for entry in mps_json:
            row = _parse_mp(entry)
            if row is None:
                log.warning("term %d: skipping malformed MP entry %r", term, entry)
                continue
            parsed[row.id] = row

    existing = _load_existing_mps(conn, term)
    for missing_id in sorted(existing.keys() - parsed.keys()):
        log.warning("term %d: MP %d is in the database but missing from the MP list", term, missing_id)
    to_insert = [r for r in parsed.values() if r.id not in existing]
    to_update = [r for r in parsed.values() if r.id in existing and existing[r.id] != r]

    with conn.transaction(), conn.cursor() as cur:
        if to_insert:
            cur.executemany(
                "INSERT INTO mp"
                " (term, id, first_name, last_name, full_name, active, district_num, district_name)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        term,
                        r.id,
                        r.first_name,
                        r.last_name,
                        r.full_name,
                        r.active,
                        r.district_num,
                        r.district_name,
                    )
                    for r in to_insert
                ],
            )
        if to_update:
            cur.executemany(
                "UPDATE mp SET first_name = %s, last_name = %s, full_name = %s, active = %s,"
                " district_num = %s, district_name = %s WHERE term = %s AND id = %s",
                [
                    (
                        r.first_name,
                        r.last_name,
                        r.full_name,
                        r.active,
                        r.district_num,
                        r.district_name,
                        term,
                        r.id,
                    )
                    for r in to_update
                ],
            )
    return MpLoad(total=len(parsed), added=len(to_insert), updated=len(to_update))


def _parse_mp(entry: JSON) -> _MpRow | None:
    if not isinstance(entry, dict):
        return None
    mp_id = int_field(entry, "id")
    first = str_field(entry, "firstName")
    last = str_field(entry, "lastName")
    full = str_field(entry, "firstLastName")
    active = entry.get("active")
    if (
        mp_id is None
        or mp_id <= 0
        or first is None
        or last is None
        or full is None
        or not isinstance(active, bool)
    ):
        return None
    return _MpRow(
        id=mp_id,
        first_name=first,
        last_name=last,
        full_name=full,
        active=active,
        district_num=int_field(entry, "districtNum"),
        district_name=str_field(entry, "districtName"),
    )


def _load_existing_mps(conn: Conn, term: int) -> dict[int, _MpRow]:
    with conn.cursor(row_factory=args_row(_MpRow)) as cur:
        rows = cur.execute(
            "SELECT id, first_name, last_name, full_name, active, district_num, district_name"
            " FROM mp WHERE term = %s",
            (term,),
        ).fetchall()
    return {row.id: row for row in rows}


def load_clubs(conn: Conn, term: int, clubs_json: JSON) -> int:
    """Set club names from term{term}/clubs, writing only differences; never deletes or clears a name."""
    parsed: dict[str, str] = {}
    if not isinstance(clubs_json, list):
        log.warning("term %d: clubs list is not a list (%s)", term, type(clubs_json).__name__)
    else:
        for entry in clubs_json:
            if not isinstance(entry, dict):
                log.warning("term %d: skipping malformed club entry %r", term, entry)
                continue
            club_id = str_field(entry, "id")
            name = str_field(entry, "name")
            if not club_id or not name:
                log.warning("term %d: skipping malformed club entry %r", term, entry)
                continue
            parsed[club_id] = name

    existing = _load_existing_clubs(conn, term)
    to_insert = [(term, club_id, name) for club_id, name in parsed.items() if club_id not in existing]
    to_update = [
        (name, term, club_id)
        for club_id, name in parsed.items()
        if club_id in existing and existing[club_id] != name
    ]

    with conn.transaction(), conn.cursor() as cur:
        if to_insert:
            cur.executemany("INSERT INTO club (term, id, name) VALUES (%s, %s, %s)", to_insert)
        if to_update:
            cur.executemany("UPDATE club SET name = %s WHERE term = %s AND id = %s", to_update)
    return len(parsed)


def _club_row(club_id: str, name: str | None) -> tuple[str, str | None]:
    return club_id, name


def _load_existing_clubs(conn: Conn, term: int) -> dict[str, str | None]:
    with conn.cursor(row_factory=args_row(_club_row)) as cur:
        return dict(cur.execute("SELECT id, name FROM club WHERE term = %s", (term,)).fetchall())


def load_sittings(conn: Conn, term: int, proceedings_json: JSON) -> int:
    """Upsert sittings from term{term}/proceedings; number 0 (planned) and malformed entries are skipped."""
    loaded = 0
    for entry in entries(proceedings_json):
        number, title = int_field(entry, "number"), str_field(entry, "title")
        if number is None or number <= 0 or title is None:
            if number != 0:
                log.warning("term %d: skipping malformed proceedings entry %r", term, entry)
            continue
        conn.execute(
            "INSERT INTO sitting (term, number, title) VALUES (%s, %s, %s)"
            " ON CONFLICT (term, number) DO UPDATE SET title = EXCLUDED.title",
            (term, number, title),
        )
        loaded += 1
    return loaded


# --- one day ---


def load_day(conn: Conn, raw_dir: Path, term: int, sitting: int, day: date) -> DayLoad:
    """Load one cached day; a statement that cannot be loaded is skipped and reported in failed."""
    if not sitting_exists(conn, term, sitting):
        raise ValueError(f"sitting {sitting} of term {term} is not in the database: load the sittings first")
    day_dir = raw_dir / f"term{term}/proceedings/{sitting}/{day.isoformat()}"
    listing = read_json(day_dir / "transcripts.json")
    known_mps = {r[0] for r in conn.execute("SELECT id FROM mp WHERE term = %s", (term,)).fetchall()}

    failed: dict[int, str] = {}
    ready: list[tuple[dict[str, JSON], Statement]] = []
    day_number: int | None = None
    for entry in entries(listing.get("statements") if isinstance(listing, dict) else None):
        num = int_field(entry, "num")
        if num is None or num < 0:
            log.warning("sitting %d, %s: skipping malformed statement entry %r", sitting, day, entry)
            continue
        try:
            html = (day_dir / "transcripts" / f"{num}.html").read_text(encoding="utf-8")
            parsed = parse_statement(html, term=term, sitting=sitting, day=day, num=num)
        except (OSError, StatementParseError) as e:
            if num > 0:
                failed[num] = f"{type(e).__name__}: {e}"
            continue
        day_number = day_number or parsed.sitting_day
        if num == 0:
            continue  # the day overview: everything in it is in the statements
        if not isinstance(parsed, Statement):
            failed[num] = "not a statement (no speaker heading)"
            continue
        member = int_field(entry, "memberID")
        if member and member not in known_mps:
            failed[num] = f"memberID {member} is not in the mp table"
            continue
        ready.append((entry, parsed))

    with conn.transaction():
        conn.execute(
            "INSERT INTO sitting_day (term, sitting, day, day_number) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (term, sitting, day)"
            " DO UPDATE SET day_number = COALESCE(EXCLUDED.day_number, sitting_day.day_number)",
            (term, sitting, day, day_number),
        )
        for entry, statement in ready:
            _store_statement(conn, entry, statement)
    for num, reason in failed.items():
        log.warning("sitting %d, %s, statement %d skipped: %s", sitting, day, num, reason)
    return DayLoad(day=day, statements=len(ready), failed=failed)


def _store_statement(conn: Conn, entry: dict[str, JSON], s: Statement) -> None:
    """Replace one statement as a whole: upsert the row, then its segments from scratch."""
    key = (s.term, s.sitting, s.date, s.num)
    agenda = s.agenda_item
    member = int_field(entry, "memberID")
    started_at, ended_at = local_time(entry, "startDateTime"), local_time(entry, "endDateTime")
    if started_at and ended_at and ended_at < started_at:  # the API sometimes gives an end in 1970-1972
        log.warning(
            "sitting %d, %s, statement %d: end %s before start, stored as unknown",
            s.sitting,
            s.date,
            s.num,
            ended_at,
        )
        ended_at = None
    conn.execute(
        "INSERT INTO statement (term, sitting, day, num, speaker_label, speaker_name, speaker_function,"
        " mp_id, rapporteur, secretary, unspoken, started_at, ended_at, agenda_number, agenda_title,"
        " agenda_prints, source_url)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (term, sitting, day, num) DO UPDATE SET speaker_label = EXCLUDED.speaker_label,"
        " speaker_name = EXCLUDED.speaker_name, speaker_function = EXCLUDED.speaker_function,"
        " mp_id = EXCLUDED.mp_id, rapporteur = EXCLUDED.rapporteur, secretary = EXCLUDED.secretary,"
        " unspoken = EXCLUDED.unspoken, started_at = EXCLUDED.started_at, ended_at = EXCLUDED.ended_at,"
        " agenda_number = EXCLUDED.agenda_number, agenda_title = EXCLUDED.agenda_title,"
        " agenda_prints = EXCLUDED.agenda_prints, source_url = EXCLUDED.source_url",
        (
            *key,
            s.speaker_label,
            str_field(entry, "name"),
            str_field(entry, "function") or None,
            member or None,  # memberID 0: minister or guest, not an MP
            entry.get("rapporteur") is True,
            entry.get("secretary") is True,
            entry.get("unspoken") is True,
            started_at,
            ended_at,
            agenda.number if agenda else None,
            agenda.title if agenda else None,
            agenda.prints if agenda else [],
            s.source_url,
        ),
    )
    conn.execute(
        "DELETE FROM statement_segment WHERE term = %s AND sitting = %s AND day = %s AND num = %s", key
    )
    for seq, segment in enumerate(s.segments):
        conn.execute(
            "INSERT INTO statement_segment"
            " (term, sitting, day, num, seq, speaker_label, paragraphs, interjections)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                *key,
                seq,
                segment.speaker_label,
                segment.paragraphs,
                Jsonb([i.model_dump(mode="json") for i in segment.interjections]),
            ),
        )


# --- the whole cache ---


def load_cache(conn: Conn, raw_dir: Path, term: int) -> CacheLoad:
    """Load MPs, clubs, sittings, cached days, votings, prints and interpellations, then rebuild history."""
    term_dir = raw_dir / f"term{term}"
    mps_json = read_json(term_dir / "MP.json")
    mps = load_mps(conn, term, mps_json)
    clubs_path = term_dir / "clubs.json"
    if clubs_path.is_file():
        load_clubs(conn, term, read_json(clubs_path))
    else:
        log.warning("term %d: %s is missing, skipping club names", term, clubs_path)
    sittings = load_sittings(conn, term, read_json(term_dir / "proceedings.json"))
    cached = sorted(
        (date.fromisoformat(p.parent.name), int(p.parent.parent.name))
        for p in term_dir.glob("proceedings/*/*/transcripts.json")
    )
    days = [load_day(conn, raw_dir, term, sitting, day) for day, sitting in cached]
    voting_sittings = sorted(
        int(p.name) for p in term_dir.glob("votings/*") if p.is_dir() and p.name.isdigit()
    )
    votings = [load_votings(conn, raw_dir, term, sitting) for sitting in voting_sittings]
    # Earlier dated versions plus MP.json (at its modification date) give the snapshot observations.
    earlier = [(day, current_clubs(data)) for day, data in read_versions(raw_dir, term, "MP")]
    as_of = date.fromtimestamp((term_dir / "MP.json").stat().st_mtime)
    memberships = rebuild_memberships(conn, term, current_clubs(mps_json), as_of, earlier)
    prints_path = term_dir / "prints.json"
    if prints_path.is_file():
        prints: PrintLoad | None = load_prints(conn, term, read_json(prints_path))
    else:
        log.warning("term %d: %s is missing, skipping prints", term, prints_path)
        prints = None
    interpellations_path = term_dir / "interpellations.json"
    if interpellations_path.is_file():
        interpellations: InterpellationLoad | None = load_interpellations(conn, raw_dir, term)
    else:
        log.warning("term %d: %s is missing, skipping interpellations", term, interpellations_path)
        interpellations = None
    chunks = rebuild_chunks(conn, term)
    interpellation_chunks = rebuild_interpellation_chunks(conn, term)
    return CacheLoad(
        mps=mps,
        sittings=sittings,
        days=days,
        votings=votings,
        memberships=memberships,
        prints=prints,
        interpellations=interpellations,
        chunks=chunks,
        interpellation_chunks=interpellation_chunks,
    )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings()
    try:
        with psycopg.connect(settings.database_url) as conn:
            result = load_cache(conn, settings.raw_dir, settings.term)
    except (OSError, ValueError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    failed = (
        sum(len(d.failed) for d in result.days)
        + sum(len(v.failed) for v in result.votings)
        + (len(result.prints.failed) if result.prints is not None else 0)
        + (len(result.interpellations.failed) if result.interpellations is not None else 0)
    )
    statements = sum(d.statements for d in result.days)
    votings = sum(v.votings for v in result.votings)
    prints = result.prints.prints if result.prints is not None else 0
    interpellations = result.interpellations.total if result.interpellations is not None else 0
    print(
        f"{result.mps.total} MPs ({result.mps.added} added, {result.mps.updated} updated), "
        f"{result.sittings} sittings, {len(result.days)} days, {statements} statements, "
        f"{result.chunks.total} chunks, {result.interpellation_chunks.total} interpellation chunks, "
        f"{votings} votings, {prints} prints, "
        f"{interpellations} interpellations, {result.memberships} club periods, {failed} skipped"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
