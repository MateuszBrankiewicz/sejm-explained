"""Rebuild the search chunks of a term from statement_segment.

The contract is defined by tests/db/test_chunks.py.
"""

from dataclasses import dataclass
from datetime import date

from psycopg.rows import args_row

from sejm.db.common import Conn
from sejm.search.chunks import MAX_CHARS, OVERLAP_CHARS, split_text

type _ChunkKey = tuple[int, date, int, int, int]  # (sitting, day, num, seq, idx)
type _ChunkValue = tuple[str, int, int, str]  # (speaker_label, char_start, char_end, text)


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
    """Recompute all chunks of a term in one transaction, touching only new, changed or stale rows."""
    # Validate sizes up front so an empty term still rejects invalid arguments before any DB work.
    split_text((), max_chars=max_chars, overlap_chars=overlap_chars)

    with conn.transaction():
        existing = _load_existing(conn, term)
        segments = _load_segments(conn, term)

        total = 0
        to_insert: list[tuple[int, int, date, int, int, int, str, int, int, str]] = []
        to_update: list[tuple[str, int, int, str, int, int, date, int, int, int]] = []

        for sitting, day, num, seq, speaker_label, paragraphs in segments:
            for idx, chunk in enumerate(
                split_text(paragraphs, max_chars=max_chars, overlap_chars=overlap_chars)
            ):
                total += 1
                key: _ChunkKey = (sitting, day, num, seq, idx)
                value: _ChunkValue = (speaker_label, chunk.start, chunk.end, chunk.text)
                previous = existing.pop(key, None)
                if previous is None:
                    to_insert.append((term, *key, *value))
                elif previous != value:
                    to_update.append((*value, term, *key))

        # Everything left in `existing` was not produced by any current segment.
        to_delete = [(term, *key) for key in existing]

        with conn.cursor() as cur:
            if to_delete:
                cur.executemany(
                    "DELETE FROM chunk"
                    " WHERE term = %s AND sitting = %s AND day = %s AND num = %s AND seq = %s AND idx = %s",
                    to_delete,
                )
            if to_insert:
                cur.executemany(
                    "INSERT INTO chunk"
                    " (term, sitting, day, num, seq, idx, speaker_label, char_start, char_end, text)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    to_insert,
                )
            if to_update:
                cur.executemany(
                    "UPDATE chunk SET speaker_label = %s, char_start = %s, char_end = %s, text = %s"
                    " WHERE term = %s AND sitting = %s AND day = %s AND num = %s AND seq = %s AND idx = %s",
                    to_update,
                )

    return ChunkLoad(total=total, written=len(to_insert) + len(to_update), deleted=len(to_delete))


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


def _load_segments(conn: Conn, term: int) -> list[tuple[int, date, int, int, str, list[str]]]:
    with conn.cursor(row_factory=args_row(_segment_row)) as cur:
        return cur.execute(
            "SELECT sitting, day, num, seq, speaker_label, paragraphs"
            " FROM statement_segment WHERE term = %s ORDER BY sitting, day, num, seq",
            (term,),
        ).fetchall()
