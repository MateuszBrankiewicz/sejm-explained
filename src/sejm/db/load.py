"""Load the raw cache (data/raw) into the database: MPs, sittings, statements with their segments.

The contract is defined by tests/db/test_load.py. Run: python -m sejm.db.load (make load).
Every function only upserts, so loading the same cache again changes nothing.
"""

import json
import logging
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from sejm.config import Settings
from sejm.ingest.statements import Statement, StatementParseError, parse_statement
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)

Conn = psycopg.Connection[tuple[object, ...]]
WARSAW = ZoneInfo("Europe/Warsaw")  # API times have no zone; they are local time of the Sejm


@dataclass(frozen=True)
class DayLoad:
    day: date
    statements: int
    failed: dict[int, str]  # statement num -> why it was skipped


@dataclass(frozen=True)
class CacheLoad:
    mps: int
    sittings: int
    days: list[DayLoad]


# --- MPs and sittings ---


def load_mps(conn: Conn, term: int, mps_json: JSON) -> int:
    """Upsert MPs from term{term}/MP; malformed entries are skipped with a warning."""
    loaded = 0
    for entry in _entries(mps_json):
        mp_id, first, last, full = (
            _int(entry, "id"),
            _str(entry, "firstName"),
            _str(entry, "lastName"),
            _str(entry, "firstLastName"),
        )
        active = entry.get("active")
        if (
            mp_id is None
            or mp_id <= 0
            or first is None
            or last is None
            or full is None
            or not isinstance(active, bool)
        ):
            log.warning("term %d: skipping malformed MP entry %r", term, entry)
            continue
        conn.execute(
            "INSERT INTO mp (term, id, first_name, last_name, full_name, active, district_num, district_name)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (term, id) DO UPDATE SET first_name = EXCLUDED.first_name,"
            " last_name = EXCLUDED.last_name, full_name = EXCLUDED.full_name, active = EXCLUDED.active,"
            " district_num = EXCLUDED.district_num, district_name = EXCLUDED.district_name",
            (term, mp_id, first, last, full, active, _int(entry, "districtNum"), _str(entry, "districtName")),
        )
        loaded += 1
    return loaded


def load_sittings(conn: Conn, term: int, proceedings_json: JSON) -> int:
    """Upsert sittings from term{term}/proceedings; number 0 (planned) and malformed entries are skipped."""
    loaded = 0
    for entry in _entries(proceedings_json):
        number, title = _int(entry, "number"), _str(entry, "title")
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
    if (
        conn.execute("SELECT 1 FROM sitting WHERE term = %s AND number = %s", (term, sitting)).fetchone()
        is None
    ):
        raise ValueError(f"sitting {sitting} of term {term} is not in the database: load the sittings first")
    day_dir = raw_dir / f"term{term}/proceedings/{sitting}/{day.isoformat()}"
    listing: JSON = json.loads((day_dir / "transcripts.json").read_text(encoding="utf-8"))
    known_mps = {r[0] for r in conn.execute("SELECT id FROM mp WHERE term = %s", (term,)).fetchall()}

    failed: dict[int, str] = {}
    ready: list[tuple[dict[str, JSON], Statement]] = []
    day_number: int | None = None
    for entry in _entries(listing.get("statements") if isinstance(listing, dict) else None):
        num = _int(entry, "num")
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
        member = _int(entry, "memberID")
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
    member = _int(entry, "memberID")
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
            _str(entry, "name"),
            _str(entry, "function") or None,
            member or None,  # memberID 0: minister or guest, not an MP
            entry.get("rapporteur") is True,
            entry.get("secretary") is True,
            entry.get("unspoken") is True,
            _local_time(entry, "startDateTime"),
            _local_time(entry, "endDateTime"),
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
    """MPs, sittings, then every cached day with a published statement list, in date order."""
    term_dir = raw_dir / f"term{term}"
    mps = load_mps(conn, term, _read_json(term_dir / "MP.json"))
    sittings = load_sittings(conn, term, _read_json(term_dir / "proceedings.json"))
    cached = sorted(
        (date.fromisoformat(p.parent.name), int(p.parent.parent.name))
        for p in term_dir.glob("proceedings/*/*/transcripts.json")
    )
    days = [load_day(conn, raw_dir, term, sitting, day) for day, sitting in cached]
    return CacheLoad(mps=mps, sittings=sittings, days=days)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings()
    try:
        with psycopg.connect(settings.database_url) as conn:
            result = load_cache(conn, settings.raw_dir, settings.term)
    except (OSError, ValueError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    failed = sum(len(d.failed) for d in result.days)
    statements = sum(d.statements for d in result.days)
    print(
        f"{result.mps} MPs, {result.sittings} sittings, {len(result.days)} days, "
        f"{statements} statements, {failed} skipped"
    )
    return 1 if failed else 0


# --- JSON helpers: API answers are untrusted, narrow every value ---


def _read_json(path: Path) -> JSON:
    data: JSON = json.loads(path.read_text(encoding="utf-8"))
    return data


def _entries(data: JSON) -> list[dict[str, JSON]]:
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def _int(entry: dict[str, JSON], key: str) -> int | None:
    value = entry.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(entry: dict[str, JSON], key: str) -> str | None:
    value = entry.get(key)
    return value if isinstance(value, str) else None


def _local_time(entry: dict[str, JSON], key: str) -> datetime | None:
    value = _str(entry, key)
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=WARSAW)
    except ValueError:
        log.warning("statement %r: malformed %s %r", entry.get("num"), key, value)
        return None


if __name__ == "__main__":
    raise SystemExit(main())
