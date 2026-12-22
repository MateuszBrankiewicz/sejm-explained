"""Prints ("druki") into the database, from term{term}/prints.json.

The contract is defined by tests/db/test_prints.py.
"""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from psycopg.rows import args_row

from sejm.db.common import WARSAW, Conn, str_field
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)

_WHITESPACE = re.compile(r"\s+")
_MAX_DT = datetime.max.replace(tzinfo=UTC)


@dataclass(frozen=True)
class PrintLoad:
    prints: int
    added: int
    updated: int
    duplicates: list[str]
    failed: list[str]


@dataclass(frozen=True)
class _PrintRow:
    number: str
    title: str
    document_date: date | None
    delivery_date: date | None
    change_date: datetime | None
    process_prints: tuple[str, ...]
    associated_prints: tuple[str, ...]


@dataclass(frozen=True)
class _Candidate:
    row: _PrintRow
    has_own_attachment: bool


def load_prints(conn: Conn, term: int, prints_json: JSON) -> PrintLoad:
    """Upsert top-level and additional prints of a term in one transaction."""
    by_number: dict[str, list[_Candidate]] = {}
    failed: list[str] = []
    if not isinstance(prints_json, list):
        failed.append(f"answer is not a list ({type(prints_json).__name__})")
        log.warning("term %d: prints: %s", term, failed[0])

    for item in _flatten(prints_json):
        candidate, error = _parse_entry(term, item)
        if candidate is None:
            assert error is not None
            failed.append(error)
            log.warning("term %d: skipping print entry: %s", term, error)
            continue
        by_number.setdefault(candidate.row.number, []).append(candidate)

    winners, duplicates = _resolve_duplicates(term, by_number)

    with conn.transaction():
        existing = _load_existing(conn, term)
        to_insert = [r for r in winners if r.number not in existing]
        to_update = [r for r in winners if r.number in existing and existing[r.number] != r]
        with conn.cursor() as cur:
            if to_insert:
                cur.executemany(
                    "INSERT INTO print (term, number, title, document_date, delivery_date, change_date,"
                    " process_prints, associated_prints) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    [
                        (
                            term,
                            r.number,
                            r.title,
                            r.document_date,
                            r.delivery_date,
                            r.change_date,
                            list(r.process_prints),
                            list(r.associated_prints),
                        )
                        for r in to_insert
                    ],
                )
            if to_update:
                cur.executemany(
                    "UPDATE print SET title = %s, document_date = %s, delivery_date = %s,"
                    " change_date = %s, process_prints = %s, associated_prints = %s"
                    " WHERE term = %s AND number = %s",
                    [
                        (
                            r.title,
                            r.document_date,
                            r.delivery_date,
                            r.change_date,
                            list(r.process_prints),
                            list(r.associated_prints),
                            term,
                            r.number,
                        )
                        for r in to_update
                    ],
                )

    return PrintLoad(
        prints=len(winners),
        added=len(to_insert),
        updated=len(to_update),
        duplicates=duplicates,
        failed=failed,
    )


def _flatten(prints_json: JSON) -> list[JSON]:
    """Top-level prints followed by their additionalPrints (additionalPrints are never nested deeper)."""
    if not isinstance(prints_json, list):
        return []
    items: list[JSON] = []
    for entry in prints_json:
        items.append(entry)
        if isinstance(entry, dict):
            additional = entry.get("additionalPrints")
            if isinstance(additional, list):
                items.extend(additional)
    return items


def _parse_entry(term: int, entry: JSON) -> tuple[_Candidate | None, str | None]:
    if not isinstance(entry, dict):
        return None, f"not an object ({type(entry).__name__})"
    raw_number = str_field(entry, "number")
    number = _clean_number(raw_number) if raw_number is not None else ""
    raw_title = str_field(entry, "title")
    title = " ".join(raw_title.split()) if raw_title is not None else ""
    if not number or not title:
        return None, f"{number or '<no number>'}: missing or empty number or title"

    row = _PrintRow(
        number=number,
        title=title,
        document_date=_parse_date(term, number, entry, "documentDate"),
        delivery_date=_parse_date(term, number, entry, "deliveryDate"),
        change_date=_parse_datetime(term, number, entry, "changeDate"),
        process_prints=_clean_numbers(entry, "processPrint"),
        associated_prints=_clean_numbers(entry, "numberAssociated"),
    )
    return _Candidate(row=row, has_own_attachment=_has_own_attachment(entry, number)), None


def _clean_number(value: str) -> str:
    return _WHITESPACE.sub("", value)


def _clean_numbers(entry: dict[str, JSON], key: str) -> tuple[str, ...]:
    raw = entry.get(key)
    if not isinstance(raw, list):
        return ()
    return tuple(cleaned for v in raw if isinstance(v, str) and (cleaned := _clean_number(v)))


def _has_own_attachment(entry: dict[str, JSON], number: str) -> bool:
    attachments = entry.get("attachments")
    if not isinstance(attachments, list):
        return False
    return any(isinstance(a, str) and _clean_number(Path(a).stem) == number for a in attachments)


def _parse_date(term: int, number: str, entry: dict[str, JSON], key: str) -> date | None:
    value = str_field(entry, key)
    if value is not None:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    log.warning("term %d, print %s: missing or malformed %s %r", term, number, key, entry.get(key))
    return None


def _parse_datetime(term: int, number: str, entry: dict[str, JSON], key: str) -> datetime | None:
    value = str_field(entry, key)
    if value is not None:
        try:
            dt = datetime.fromisoformat(value)
            dt = dt.replace(tzinfo=WARSAW) if dt.tzinfo is None else dt
            return dt.astimezone(UTC)
        except (ValueError, OverflowError):  # OverflowError: "0001-01-01T00:00:00", an empty .NET date
            pass
    log.warning("term %d, print %s: missing or malformed %s %r", term, number, key, entry.get(key))
    return None


def _rank(
    candidate: _Candidate,
) -> tuple[bool, bool, datetime, bool, date, bool, date, str, tuple[str, ...], tuple[str, ...]]:
    """Total order for conflicting copies (smaller wins): own attachment, earliest changeDate, then fields."""
    r = candidate.row
    return (
        not candidate.has_own_attachment,
        r.change_date is None,
        r.change_date if r.change_date is not None else _MAX_DT,
        r.document_date is None,
        r.document_date if r.document_date is not None else date.max,
        r.delivery_date is None,
        r.delivery_date if r.delivery_date is not None else date.max,
        r.title,
        r.process_prints,
        r.associated_prints,
    )


def _resolve_duplicates(
    term: int, by_number: dict[str, list[_Candidate]]
) -> tuple[list[_PrintRow], list[str]]:
    winners: list[_PrintRow] = []
    duplicates: list[str] = []
    for number in sorted(by_number):
        # Identical copies (e.g. a shared additional print under two parents) collapse without a warning.
        unique: dict[_PrintRow, bool] = {}
        for c in by_number[number]:
            unique[c.row] = unique.get(c.row, False) or c.has_own_attachment
        ranked = sorted((_Candidate(row, has_att) for row, has_att in unique.items()), key=_rank)
        winners.append(ranked[0].row)
        for dropped in ranked[1:]:
            log.warning(
                "term %d, print %s: duplicate with different content dropped (%r)",
                term,
                number,
                dropped.row.title,
            )
            duplicates.append(number)
    return winners, duplicates


def _existing_row(
    number: str,
    title: str,
    document_date: date | None,
    delivery_date: date | None,
    change_date: datetime | None,
    process_prints: list[str],
    associated_prints: list[str],
) -> _PrintRow:
    return _PrintRow(
        number=number,
        title=title,
        document_date=document_date,
        delivery_date=delivery_date,
        change_date=change_date.astimezone(UTC) if change_date is not None else None,
        process_prints=tuple(process_prints),
        associated_prints=tuple(associated_prints),
    )


def _load_existing(conn: Conn, term: int) -> dict[str, _PrintRow]:
    with conn.cursor(row_factory=args_row(_existing_row)) as cur:
        rows = cur.execute(
            "SELECT number, title, document_date, delivery_date, change_date,"
            " process_prints, associated_prints FROM print WHERE term = %s",
            (term,),
        ).fetchall()
    return {row.number: row for row in rows}
