"""Rebuild the search chunks of a term from statement segments and interpellations.

The contract is defined by tests/db/test_chunks.py and tests/db/test_interpellation_chunks.py.
"""

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from typing import LiteralString

from psycopg.rows import args_row

from sejm.db.common import Conn
from sejm.search.chunks import MAX_CHARS, OVERLAP_CHARS, split_text

type _ChunkKey = tuple[int, date, int, int, int]  # (sitting, day, num, seq, idx)
type _ChunkValue = tuple[str, int, int, str]  # (speaker_label, char_start, char_end, text)

type _InterpChunkKey = tuple[int, str | None, int]  # (num, reply_key, idx)
type _InterpChunkValue = tuple[int, int, str]  # (char_start, char_end, text)

_PLACEHOLDER_MAX_CHARS = 100
_PLACEHOLDER_MARKER = "załącz"


@dataclass(frozen=True)
class ChunkLoad:
    total: int
    written: int
    deleted: int


def rebuild_chunks(
    conn: Conn,
    term: int,
    *,
    max_chars: int = MAX_CHARS,
    overlap_chars: int = OVERLAP_CHARS,
) -> ChunkLoad:
    """Recompute all statement chunks of a term in one transaction, touching only differences."""
    return _sync_chunks(
        conn,
        term,
        max_chars=max_chars,
        overlap_chars=overlap_chars,
        load_existing=_load_existing,
        produce=_produce_statement_chunks,
        delete_sql=(
            "DELETE FROM chunk"
            " WHERE term = %s AND sitting = %s AND day = %s AND num = %s AND seq = %s AND idx = %s"
        ),
        insert_sql=(
            "INSERT INTO chunk"
            " (term, sitting, day, num, seq, idx, speaker_label, char_start, char_end, text)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        ),
        update_sql=(
            "UPDATE chunk SET speaker_label = %s, char_start = %s, char_end = %s, text = %s"
            " WHERE term = %s AND sitting = %s AND day = %s AND num = %s AND seq = %s AND idx = %s"
        ),
    )


def rebuild_interpellation_chunks(
    conn: Conn,
    term: int,
    *,
    max_chars: int = MAX_CHARS,
    overlap_chars: int = OVERLAP_CHARS,
) -> ChunkLoad:
    """Recompute all interpellation and reply chunks of a term in one transaction, touching only diffs."""
    return _sync_chunks(
        conn,
        term,
        max_chars=max_chars,
        overlap_chars=overlap_chars,
        load_existing=_load_existing_interpellation,
        produce=_produce_interpellation_chunks,
        # IS NOT DISTINCT FROM matches NULL reply_key (the question) as well as text keys.
        delete_sql=(
            "DELETE FROM interpellation_chunk"
            " WHERE term = %s AND num = %s AND reply_key IS NOT DISTINCT FROM %s AND idx = %s"
        ),
        insert_sql=(
            "INSERT INTO interpellation_chunk"
            " (term, num, reply_key, idx, char_start, char_end, text)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)"
        ),
        update_sql=(
            "UPDATE interpellation_chunk SET char_start = %s, char_end = %s, text = %s"
            " WHERE term = %s AND num = %s AND reply_key IS NOT DISTINCT FROM %s AND idx = %s"
        ),
    )


def _sync_chunks[K: tuple[object, ...], V: tuple[object, ...]](
    conn: Conn,
    term: int,
    *,
    max_chars: int,
    overlap_chars: int,
    load_existing: Callable[[Conn, int], dict[K, V]],
    produce: Callable[[Conn, int, int, int], Iterable[tuple[K, V]]],
    delete_sql: LiteralString,
    insert_sql: LiteralString,
    update_sql: LiteralString,
) -> ChunkLoad:
    # Validate sizes up front so an empty term still rejects invalid arguments before any DB work.
    split_text((), max_chars=max_chars, overlap_chars=overlap_chars)

    with conn.transaction():
        existing = load_existing(conn, term)
        total = 0
        to_insert: list[tuple[object, ...]] = []
        to_update: list[tuple[object, ...]] = []

        for key, value in produce(conn, term, max_chars, overlap_chars):
            total += 1
            previous = existing.pop(key, None)
            if previous is None:
                to_insert.append((term, *key, *value))
            elif previous != value:
                to_update.append((*value, term, *key))

        # Everything left in `existing` was not produced by any current source.
        to_delete = [(term, *key) for key in existing]

        with conn.cursor() as cur:
            if to_delete:
                cur.executemany(delete_sql, to_delete)
            if to_insert:
                cur.executemany(insert_sql, to_insert)
            if to_update:
                cur.executemany(update_sql, to_update)

    return ChunkLoad(total=total, written=len(to_insert) + len(to_update), deleted=len(to_delete))


# --- statement chunks ---


def _existing_row(
    sitting: int,
    day: date,
    num: int,
    seq: int,
    idx: int,
    speaker_label: str,
    char_start: int,
    char_end: int,
    text: str,
) -> tuple[_ChunkKey, _ChunkValue]:
    return (sitting, day, num, seq, idx), (speaker_label, char_start, char_end, text)


def _load_existing(conn: Conn, term: int) -> dict[_ChunkKey, _ChunkValue]:
    with conn.cursor(row_factory=args_row(_existing_row)) as cur:
        rows = cur.execute(
            "SELECT sitting, day, num, seq, idx, speaker_label, char_start, char_end, text"
            " FROM chunk WHERE term = %s",
            (term,),
        ).fetchall()
    return dict(rows)


def _segment_row(
    sitting: int,
    day: date,
    num: int,
    seq: int,
    speaker_label: str,
    paragraphs: list[str],
) -> tuple[int, date, int, int, str, list[str]]:
    return sitting, day, num, seq, speaker_label, paragraphs


def _produce_statement_chunks(
    conn: Conn, term: int, max_chars: int, overlap_chars: int
) -> Iterator[tuple[_ChunkKey, _ChunkValue]]:
    with conn.cursor(row_factory=args_row(_segment_row)) as cur:
        segments = cur.execute(
            "SELECT sitting, day, num, seq, speaker_label, paragraphs"
            " FROM statement_segment WHERE term = %s ORDER BY sitting, day, num, seq",
            (term,),
        ).fetchall()
    for sitting, day, num, seq, speaker_label, paragraphs in segments:
        for idx, chunk in enumerate(split_text(paragraphs, max_chars=max_chars, overlap_chars=overlap_chars)):
            yield (sitting, day, num, seq, idx), (speaker_label, chunk.start, chunk.end, chunk.text)


# --- interpellation chunks ---


def _existing_interp_row(
    num: int,
    reply_key: str | None,
    idx: int,
    char_start: int,
    char_end: int,
    text: str,
) -> tuple[_InterpChunkKey, _InterpChunkValue]:
    return (num, reply_key, idx), (char_start, char_end, text)


def _load_existing_interpellation(conn: Conn, term: int) -> dict[_InterpChunkKey, _InterpChunkValue]:
    with conn.cursor(row_factory=args_row(_existing_interp_row)) as cur:
        rows = cur.execute(
            "SELECT num, reply_key, idx, char_start, char_end, text"
            " FROM interpellation_chunk WHERE term = %s",
            (term,),
        ).fetchall()
    return dict(rows)


def _interp_text_row(
    num: int,
    reply_key: str | None,
    paragraphs: list[str],
) -> tuple[int, str | None, list[str]]:
    return num, reply_key, paragraphs


def _is_attachment_placeholder(paragraphs: Sequence[str]) -> bool:
    """Short replies pointing only to a PDF attachment carry no searchable answer."""
    whole = "\n".join(paragraphs)
    return len(whole) <= _PLACEHOLDER_MAX_CHARS and _PLACEHOLDER_MARKER in whole.lower()


def _produce_interpellation_chunks(
    conn: Conn, term: int, max_chars: int, overlap_chars: int
) -> Iterator[tuple[_InterpChunkKey, _InterpChunkValue]]:
    # Replies without a key are excluded: a NULL reply_key would collide with the question.
    with conn.cursor(row_factory=args_row(_interp_text_row)) as cur:
        texts = cur.execute(
            "SELECT num, NULL::text AS reply_key, paragraphs FROM interpellation"
            " WHERE term = %s AND paragraphs IS NOT NULL"
            " UNION ALL"
            " SELECT num, key AS reply_key, paragraphs FROM interpellation_reply"
            " WHERE term = %s AND key IS NOT NULL AND paragraphs IS NOT NULL"
            " ORDER BY num, reply_key NULLS FIRST",
            (term, term),
        ).fetchall()
    for num, reply_key, paragraphs in texts:
        if reply_key is not None and _is_attachment_placeholder(paragraphs):
            continue
        for idx, chunk in enumerate(split_text(paragraphs, max_chars=max_chars, overlap_chars=overlap_chars)):
            yield (num, reply_key, idx), (chunk.start, chunk.end, chunk.text)
