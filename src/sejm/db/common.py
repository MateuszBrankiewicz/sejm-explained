"""Shared by the loaders: connection type, Warsaw time, and narrowing of untrusted API JSON."""

import json
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

from sejm.jsontypes import JSON

log = logging.getLogger(__name__)

Conn = psycopg.Connection[tuple[object, ...]]
WARSAW = ZoneInfo("Europe/Warsaw")  # API times have no zone; they are local time of the Sejm


def read_json(path: Path) -> JSON:
    data: JSON = json.loads(path.read_text(encoding="utf-8"))
    return data


def entries(data: JSON) -> list[dict[str, JSON]]:
    """The objects of a JSON list; anything else gives an empty list."""
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def int_field(entry: dict[str, JSON], key: str) -> int | None:
    value = entry.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def str_field(entry: dict[str, JSON], key: str) -> str | None:
    value = entry.get(key)
    return value if isinstance(value, str) else None


def local_time(entry: dict[str, JSON], key: str) -> datetime | None:
    """An API time (no zone) as Warsaw time; None when missing or malformed (with a warning)."""
    value = str_field(entry, key)
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=WARSAW)
    except ValueError:
        log.warning("malformed %s %r in %r", key, value, {k: entry.get(k) for k in ("num", "votingNumber")})
        return None


def sitting_exists(conn: Conn, term: int, sitting: int) -> bool:
    return (
        conn.execute("SELECT 1 FROM sitting WHERE term = %s AND number = %s", (term, sitting)).fetchone()
        is not None
    )
