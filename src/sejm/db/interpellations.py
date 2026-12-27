"""Interpellations into the database, from term{term}/interpellations.json and cached HTML bodies.

The contract is defined by tests/db/test_interpellations.py.
"""

import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path

from psycopg.rows import args_row

from sejm.db.common import WARSAW, Conn, int_field, read_json, str_field
from sejm.ingest.interpellations import InterpellationParseError, parse_body
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)

# Added to seq while replies change places; far above the longest list of replies.
_PARKING = 10_000

_SAFE_KEY = re.compile(r"^[^/\\?#\s]+$")


@dataclass(frozen=True)
class InterpellationLoad:
    total: int
    added: int
    updated: int
    without_text: int
    failed: list[str]


@dataclass(frozen=True)
class _InterpRow:
    num: int
    title: str
    receipt_date: date
    sent_date: date | None
    last_modified: datetime
    recipients: tuple[str, ...]
    paragraphs: tuple[str, ...] | None
    source_url: str


@dataclass(frozen=True)
class _ReplyRow:
    seq: int
    key: str | None
    author: str
    receipt_date: date
    last_modified: datetime
    prolongation: bool
    only_attachment: bool
    paragraphs: tuple[str, ...] | None
    source_url: str | None


@dataclass(frozen=True)
class _ParsedInterp:
    row: _InterpRow
    authors: tuple[int, ...]
    replies: tuple[_ReplyRow, ...]


def load_interpellations(conn: Conn, raw_dir: Path, term: int) -> InterpellationLoad:
    """Load interpellations of a term from the raw cache in one transaction, writing only differences."""
    list_path = raw_dir / f"term{term}/interpellations.json"
    listing = read_json(list_path)
    if not isinstance(listing, list):
        msg = f"interpellations list is not a list ({type(listing).__name__})"
        log.warning("term %d: %s", term, msg)
        return InterpellationLoad(total=0, added=0, updated=0, without_text=0, failed=[msg])

    base_dir = raw_dir / f"term{term}/interpellations"

    with conn.transaction():
        known_mps = _load_known_mps(conn, term)
        existing_interps = _load_existing_interps(conn, term)
        existing_authors = _load_existing_authors(conn, term)
        existing_replies = _load_existing_replies(conn, term)

        parsed: list[_ParsedInterp] = []
        failed: list[str] = []
        seen_nums: set[int] = set()

        for entry in listing:
            item, error, body_errors = _parse_entry(
                entry,
                known_mps=known_mps,
                base_dir=base_dir,
                existing_interps=existing_interps,
                existing_replies=existing_replies,
            )
            if item is None:
                assert error is not None
                failed.append(error)
                log.warning("term %d: skipping interpellation: %s", term, error)
                continue
            if item.row.num in seen_nums:
                dup_msg = f"interpellation {item.row.num}: duplicate entry in list"
                failed.append(dup_msg)
                log.warning("term %d: %s", term, dup_msg)
                continue
            seen_nums.add(item.row.num)
            for berr in body_errors:
                failed.append(berr)
                log.warning("term %d: %s", term, berr)
            parsed.append(item)

        parsed, conflicts = _without_key_conflicts(parsed, existing_replies)
        for conflict in conflicts:
            failed.append(conflict)
            log.warning("term %d: skipping interpellation: %s", term, conflict)

        added = 0
        updated = 0
        without_text = 0

        interps_to_insert: list[
            tuple[int, int, str, date, date | None, datetime, list[str], list[str] | None, str]
        ] = []
        interps_to_update: list[
            tuple[str, date, date | None, datetime, list[str], list[str] | None, str, int, int]
        ] = []
        authors_to_delete: list[tuple[int, int]] = []
        authors_to_insert: list[tuple[int, int, int, int]] = []
        replies_to_delete: list[tuple[int, int, int]] = []
        replies_to_update: list[
            tuple[str, date, datetime, bool, bool, list[str] | None, str | None, int, int, int]
        ] = []
        replies_to_move: list[tuple[int, int, int, int]] = []
        replies_to_insert: list[
            tuple[
                int,
                int,
                int,
                str | None,
                str,
                date,
                datetime,
                bool,
                bool,
                list[str] | None,
                str | None,
            ]
        ] = []

        for item in parsed:
            r = item.row
            if r.paragraphs is None:
                without_text += 1

            prev = existing_interps.get(r.num)
            if prev is None:
                added += 1
                interps_to_insert.append(
                    (
                        term,
                        r.num,
                        r.title,
                        r.receipt_date,
                        r.sent_date,
                        r.last_modified,
                        list(r.recipients),
                        list(r.paragraphs) if r.paragraphs is not None else None,
                        r.source_url,
                    )
                )
                for pos, mp_id in enumerate(item.authors):
                    authors_to_insert.append((term, r.num, mp_id, pos))
                for rep in item.replies:
                    replies_to_insert.append(_reply_params(term, r.num, rep))
                continue

            row_changed = prev != r
            authors_changed = existing_authors.get(r.num, ()) != item.authors
            replies_changed = _diff_replies(
                term,
                r.num,
                existing_replies.get(r.num, ()),
                item.replies,
                replies_to_delete,
                replies_to_update,
                replies_to_move,
                replies_to_insert,
            )

            if row_changed:
                interps_to_update.append(
                    (
                        r.title,
                        r.receipt_date,
                        r.sent_date,
                        r.last_modified,
                        list(r.recipients),
                        list(r.paragraphs) if r.paragraphs is not None else None,
                        r.source_url,
                        term,
                        r.num,
                    )
                )
            if authors_changed:
                authors_to_delete.append((term, r.num))
                for pos, mp_id in enumerate(item.authors):
                    authors_to_insert.append((term, r.num, mp_id, pos))
            if row_changed or authors_changed or replies_changed:
                updated += 1

        with conn.cursor() as cur:
            if interps_to_insert:
                cur.executemany(
                    "INSERT INTO interpellation (term, num, title, receipt_date, sent_date,"
                    " last_modified, recipients, paragraphs, source_url)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    interps_to_insert,
                )
            if interps_to_update:
                cur.executemany(
                    "UPDATE interpellation SET title = %s, receipt_date = %s, sent_date = %s,"
                    " last_modified = %s, recipients = %s, paragraphs = %s, source_url = %s"
                    " WHERE term = %s AND num = %s",
                    interps_to_update,
                )
            if authors_to_delete:
                cur.executemany(
                    "DELETE FROM interpellation_author WHERE term = %s AND num = %s",
                    authors_to_delete,
                )
            if authors_to_insert:
                cur.executemany(
                    "INSERT INTO interpellation_author (term, num, mp_id, position) VALUES (%s, %s, %s, %s)",
                    authors_to_insert,
                )
            if replies_to_delete:
                # All DELETEs run before any INSERT because (term, key) is unique across the whole term.
                cur.executemany(
                    "DELETE FROM interpellation_reply WHERE term = %s AND num = %s AND seq = %s",
                    replies_to_delete,
                )
            if replies_to_update:
                cur.executemany(
                    "UPDATE interpellation_reply SET author = %s, receipt_date = %s, last_modified = %s,"
                    " prolongation = %s, only_attachment = %s, paragraphs = %s, source_url = %s"
                    " WHERE term = %s AND num = %s AND seq = %s",
                    replies_to_update,
                )
            if replies_to_move:
                # In two steps, because the new place may still be taken by another reply that moves.
                # After the content, so that only seq changes here, which row_history does not record.
                cur.executemany(
                    "UPDATE interpellation_reply SET seq = seq + %s"
                    " WHERE term = %s AND num = %s AND seq = %s",
                    [(_PARKING, term, num, old_seq) for _, term, num, old_seq in replies_to_move],
                )
                cur.executemany(
                    "UPDATE interpellation_reply SET seq = %s WHERE term = %s AND num = %s AND seq = %s",
                    [(seq, term, num, old_seq + _PARKING) for seq, term, num, old_seq in replies_to_move],
                )
            if replies_to_insert:
                cur.executemany(
                    "INSERT INTO interpellation_reply (term, num, seq, key, author, receipt_date,"
                    " last_modified, prolongation, only_attachment, paragraphs, source_url)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    replies_to_insert,
                )

    return InterpellationLoad(
        total=len(parsed),
        added=added,
        updated=updated,
        without_text=without_text,
        failed=failed,
    )


def _without_key_conflicts(
    parsed: list[_ParsedInterp], existing_replies: dict[int, tuple[_ReplyRow, ...]]
) -> tuple[list[_ParsedInterp], list[str]]:
    """Leave out interpellations with a reply key that another one holds: (term, key) is unique.

    One that is left out keeps its stored replies, which may block yet another one, hence the loop.
    """
    conflicts: list[str] = []
    while True:
        written = {item.row.num for item in parsed}
        owner = {
            r.key: num
            for num, replies in existing_replies.items()
            if num not in written
            for r in replies
            if r.key is not None
        }
        accepted: list[_ParsedInterp] = []
        for item in parsed:
            num = item.row.num
            keys = [r.key for r in item.replies if r.key is not None]
            taken = next((k for k in keys if k in owner), None)
            if taken is not None:
                conflicts.append(f"interpellation {num}: reply key {taken!r} belongs to {owner[taken]}")
                continue
            owner.update(dict.fromkeys(keys, num))
            accepted.append(item)
        if len(accepted) == len(parsed):
            return accepted, conflicts
        parsed = accepted


def _match_replies(
    prev: tuple[_ReplyRow, ...], curr: tuple[_ReplyRow, ...]
) -> list[tuple[_ReplyRow, _ReplyRow]]:
    """Pairs (stored, listed) of the same reply, wherever it is in the list.

    The key decides. A prolongation has none: it is matched by its content, the rest in their order.
    """
    by_key = {rep.key: rep for rep in prev if rep.key is not None}
    pairs = [(by_key[rep.key], rep) for rep in curr if rep.key in by_key]
    unmatched_prev = [rep for rep in prev if rep.key is None]
    unmatched_curr: list[_ReplyRow] = []
    for new in curr:
        if new.key is not None:
            continue
        old = next((rep for rep in unmatched_prev if replace(rep, seq=new.seq) == new), None)
        if old is None:
            unmatched_curr.append(new)
        else:
            unmatched_prev.remove(old)
            pairs.append((old, new))
    return pairs + list(zip(unmatched_prev, unmatched_curr, strict=False))


def _diff_replies(
    term: int,
    num: int,
    prev: tuple[_ReplyRow, ...],
    curr: tuple[_ReplyRow, ...],
    to_delete: list[tuple[int, int, int]],
    to_update: list[tuple[str, date, datetime, bool, bool, list[str] | None, str | None, int, int, int]],
    to_move: list[tuple[int, int, int, int]],
    to_insert: list[
        tuple[int, int, int, str | None, str, date, datetime, bool, bool, list[str] | None, str | None]
    ],
) -> bool:
    """Append the changes of single replies; return whether anything changed."""
    if prev == curr:
        return False
    pairs = _match_replies(prev, curr)
    for old, new in pairs:
        in_old_place = replace(new, seq=old.seq)
        if in_old_place != old:
            to_update.append(_reply_update_params(term, num, in_old_place))
        if new.seq != old.seq:
            to_move.append((new.seq, term, num, old.seq))
    kept = {old.seq for old, _ in pairs}
    stored = {new.seq for _, new in pairs}
    to_delete.extend((term, num, rep.seq) for rep in prev if rep.seq not in kept)
    to_insert.extend(_reply_params(term, num, rep) for rep in curr if rep.seq not in stored)
    return True


def _reply_params(
    term: int, num: int, rep: _ReplyRow
) -> tuple[int, int, int, str | None, str, date, datetime, bool, bool, list[str] | None, str | None]:
    return (
        term,
        num,
        rep.seq,
        rep.key,
        rep.author,
        rep.receipt_date,
        rep.last_modified,
        rep.prolongation,
        rep.only_attachment,
        list(rep.paragraphs) if rep.paragraphs is not None else None,
        rep.source_url,
    )


def _reply_update_params(
    term: int, num: int, rep: _ReplyRow
) -> tuple[str, date, datetime, bool, bool, list[str] | None, str | None, int, int, int]:
    return (
        rep.author,
        rep.receipt_date,
        rep.last_modified,
        rep.prolongation,
        rep.only_attachment,
        list(rep.paragraphs) if rep.paragraphs is not None else None,
        rep.source_url,
        term,
        num,
        rep.seq,
    )


def _parse_entry(
    entry: JSON,
    *,
    known_mps: set[int],
    base_dir: Path,
    existing_interps: dict[int, _InterpRow],
    existing_replies: dict[int, tuple[_ReplyRow, ...]],
) -> tuple[_ParsedInterp | None, str | None, list[str]]:
    if not isinstance(entry, dict):
        return None, f"not an object ({type(entry).__name__})", []

    num = int_field(entry, "num")
    if num is None or num <= 0:
        return None, f"missing or invalid num: {entry.get('num')!r}", []

    title = str_field(entry, "title")
    if not title:
        return None, f"interpellation {num}: missing or empty title", []

    receipt_date = _parse_date(entry, "receiptDate")
    if receipt_date is None:
        return None, f"interpellation {num}: missing or invalid receiptDate {entry.get('receiptDate')!r}", []

    raw_sent = entry.get("sentDate")
    if raw_sent is None:
        sent_date = None
    else:
        sent_date = _parse_date(entry, "sentDate")
        if sent_date is None:
            return None, f"interpellation {num}: invalid sentDate {raw_sent!r}", []

    last_modified = _parse_utc_datetime(entry, "lastModified")
    if last_modified is None:
        return (
            None,
            f"interpellation {num}: missing or invalid lastModified {entry.get('lastModified')!r}",
            [],
        )

    authors, author_err = _parse_authors(num, entry.get("from"), known_mps)
    if authors is None:
        return None, author_err, []

    raw_to = entry.get("to")
    if not isinstance(raw_to, list) or not all(isinstance(r, str) for r in raw_to):
        return None, f"interpellation {num}: missing or invalid recipients (to)", []
    recipients = tuple(r for r in raw_to if isinstance(r, str))

    source_url = _link_href(entry, "web-description")
    if source_url is None:
        return None, f"interpellation {num}: missing web-description link", []

    raw_replies = entry.get("replies")
    if not isinstance(raw_replies, list):
        return None, f"interpellation {num}: missing or invalid replies list", []

    existing_reply_text: dict[str, tuple[str, ...]] = {
        r.key: r.paragraphs
        for r in existing_replies.get(num, ())
        if r.key is not None and r.paragraphs is not None
    }

    body_errors: list[str] = []
    parsed_replies: list[_ReplyRow] = []
    seen_reply_keys: set[str] = set()
    for seq, raw_rep in enumerate(raw_replies):
        rep, rep_err, rep_body_err = _parse_reply(
            num,
            seq,
            raw_rep,
            base_dir=base_dir,
            existing_reply_text=existing_reply_text,
        )
        if rep is None:
            return None, rep_err, []
        if rep.key is not None:
            if rep.key in seen_reply_keys:
                return None, f"interpellation {num}: duplicate reply key {rep.key!r}", []
            seen_reply_keys.add(rep.key)
        if rep_body_err is not None:
            body_errors.append(rep_body_err)
        parsed_replies.append(rep)

    # Question body: parse only after metadata is valid, keeping stored text on missing or broken files.
    existing_interp = existing_interps.get(num)
    prev_paragraphs = existing_interp.paragraphs if existing_interp is not None else None
    paragraphs, q_err = _read_body_paragraphs(
        base_dir / str(num) / "body.html",
        num=num,
        fallback=prev_paragraphs,
        label=f"interpellation {num}",
    )
    if q_err is not None:
        body_errors.append(q_err)

    row = _InterpRow(
        num=num,
        title=title,
        receipt_date=receipt_date,
        sent_date=sent_date,
        last_modified=last_modified,
        recipients=recipients,
        paragraphs=paragraphs,
        source_url=source_url,
    )
    return _ParsedInterp(row=row, authors=authors, replies=tuple(parsed_replies)), None, body_errors


def _parse_authors(num: int, raw: JSON, known_mps: set[int]) -> tuple[tuple[int, ...] | None, str | None]:
    if not isinstance(raw, list):
        return None, f"interpellation {num}: missing or invalid authors (from)"
    authors: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if not isinstance(item, str) or not (item.isascii() and item.isdigit()):
            return None, f"interpellation {num}: invalid MP id {item!r}"
        mp_id = int(item)
        if mp_id <= 0 or mp_id not in known_mps:
            return None, f"interpellation {num}: unknown MP {mp_id}"
        if mp_id in seen:
            return None, f"interpellation {num}: duplicate MP {mp_id}"
        seen.add(mp_id)
        authors.append(mp_id)
    return tuple(authors), None


def _parse_reply(
    num: int,
    seq: int,
    raw: JSON,
    *,
    base_dir: Path,
    existing_reply_text: dict[str, tuple[str, ...]],
) -> tuple[_ReplyRow | None, str | None, str | None]:
    if not isinstance(raw, dict):
        return None, f"interpellation {num}: reply {seq} is not an object", None

    author = str_field(raw, "from")
    if author is None:
        return None, f"interpellation {num}: reply {seq} missing author", None

    receipt_date = _parse_date(raw, "receiptDate")
    if receipt_date is None:
        return None, f"interpellation {num}: reply {seq} missing or invalid receiptDate", None

    last_modified = _parse_utc_datetime(raw, "lastModified")
    if last_modified is None:
        return None, f"interpellation {num}: reply {seq} missing or invalid lastModified", None

    prolongation = raw.get("prolongation")
    only_attachment = raw.get("onlyAttachment")
    if not isinstance(prolongation, bool) or not isinstance(only_attachment, bool):
        return None, f"interpellation {num}: reply {seq} missing or invalid boolean flags", None

    raw_key = raw.get("key")
    if raw_key is None:
        key: str | None = None
    elif isinstance(raw_key, str) and raw_key:
        key = raw_key
    else:
        return None, f"interpellation {num}: reply {seq} invalid key {raw_key!r}", None

    source_url = _link_href(raw, "web-body")

    prev_text = existing_reply_text.get(key) if key is not None else None
    body_error: str | None = None
    if key is not None and not prolongation and not only_attachment and _is_safe_key(key):
        paragraphs, body_error = _read_body_paragraphs(
            base_dir / str(num) / "reply" / key / "body.html",
            num=num,
            fallback=prev_text,
            label=f"interpellation {num} reply {key}",
        )
    else:
        paragraphs = prev_text

    return (
        _ReplyRow(
            seq=seq,
            key=key,
            author=author,
            receipt_date=receipt_date,
            last_modified=last_modified,
            prolongation=prolongation,
            only_attachment=only_attachment,
            paragraphs=paragraphs,
            source_url=source_url,
        ),
        None,
        body_error,
    )


def _read_body_paragraphs(
    path: Path,
    *,
    num: int,
    fallback: tuple[str, ...] | None,
    label: str,
) -> tuple[tuple[str, ...] | None, str | None]:
    if not path.is_file():
        return fallback, None
    try:
        html = path.read_text(encoding="utf-8")
        paragraphs = tuple(parse_body(html, num=num))
    except (OSError, UnicodeDecodeError, InterpellationParseError) as e:
        return fallback, f"{label}: {type(e).__name__}: {e}"
    if any("\x00" in p for p in paragraphs):  # PostgreSQL text cannot hold it
        return fallback, f"{label}: NUL character in the text"
    return paragraphs or fallback, None  # a page without text never erases a stored one


def _is_safe_key(key: str) -> bool:
    return key not in (".", "..") and _SAFE_KEY.fullmatch(key) is not None


def _parse_date(entry: dict[str, JSON], key: str) -> date | None:
    value = str_field(entry, key)
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_utc_datetime(entry: dict[str, JSON], key: str) -> datetime | None:
    value = str_field(entry, key)
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=WARSAW)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _link_href(entry: dict[str, JSON], rel: str) -> str | None:
    links = entry.get("links")
    if not isinstance(links, list):
        return None
    for item in links:
        if isinstance(item, dict) and item.get("rel") == rel:
            href = item.get("href")
            if isinstance(href, str) and href:
                return href
    return None


# --- bulk reads of existing state ---


def _load_known_mps(conn: Conn, term: int) -> set[int]:
    with conn.cursor() as cur:
        return {
            r[0]
            for r in cur.execute("SELECT id FROM mp WHERE term = %s", (term,)).fetchall()
            if isinstance(r[0], int)
        }


def _existing_interp_row(
    num: int,
    title: str,
    receipt_date: date,
    sent_date: date | None,
    last_modified: datetime,
    recipients: list[str],
    paragraphs: list[str] | None,
    source_url: str,
) -> _InterpRow:
    return _InterpRow(
        num=num,
        title=title,
        receipt_date=receipt_date,
        sent_date=sent_date,
        last_modified=last_modified.astimezone(UTC),
        recipients=tuple(recipients),
        paragraphs=tuple(paragraphs) if paragraphs is not None else None,
        source_url=source_url,
    )


def _load_existing_interps(conn: Conn, term: int) -> dict[int, _InterpRow]:
    with conn.cursor(row_factory=args_row(_existing_interp_row)) as cur:
        rows = cur.execute(
            "SELECT num, title, receipt_date, sent_date, last_modified, recipients, paragraphs, source_url"
            " FROM interpellation WHERE term = %s",
            (term,),
        ).fetchall()
    return {row.num: row for row in rows}


def _author_pair(num: int, mp_id: int) -> tuple[int, int]:
    return num, mp_id


def _load_existing_authors(conn: Conn, term: int) -> dict[int, tuple[int, ...]]:
    with conn.cursor(row_factory=args_row(_author_pair)) as cur:
        rows = cur.execute(
            "SELECT num, mp_id FROM interpellation_author WHERE term = %s ORDER BY num, position",
            (term,),
        ).fetchall()
    grouped: dict[int, list[int]] = {}
    for num, mp_id in rows:
        grouped.setdefault(num, []).append(mp_id)
    return {num: tuple(ids) for num, ids in grouped.items()}


def _existing_reply_row(
    num: int,
    seq: int,
    key: str | None,
    author: str,
    receipt_date: date,
    last_modified: datetime,
    prolongation: bool,
    only_attachment: bool,
    paragraphs: list[str] | None,
    source_url: str | None,
) -> tuple[int, _ReplyRow]:
    return (
        num,
        _ReplyRow(
            seq=seq,
            key=key,
            author=author,
            receipt_date=receipt_date,
            last_modified=last_modified.astimezone(UTC),
            prolongation=prolongation,
            only_attachment=only_attachment,
            paragraphs=tuple(paragraphs) if paragraphs is not None else None,
            source_url=source_url,
        ),
    )


def _load_existing_replies(conn: Conn, term: int) -> dict[int, tuple[_ReplyRow, ...]]:
    with conn.cursor(row_factory=args_row(_existing_reply_row)) as cur:
        rows = cur.execute(
            "SELECT num, seq, key, author, receipt_date, last_modified, prolongation, only_attachment,"
            " paragraphs, source_url FROM interpellation_reply WHERE term = %s ORDER BY num, seq",
            (term,),
        ).fetchall()
    grouped: dict[int, list[_ReplyRow]] = {}
    for num, row in rows:
        grouped.setdefault(num, []).append(row)
    return {num: tuple(reps) for num, reps in grouped.items()}
