"""Markdown summary of a term's loaded data (tables for docs/dane.md).

The contract is defined by tests/db/test_report.py. Run: python -m sejm.db.report (make report).
"""

import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import psycopg
from psycopg.rows import args_row

from sejm.config import Settings
from sejm.db.common import Conn

_DASH = "\N{EN DASH}"
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True)
class _LengthStats:
    count: int
    minimum: int | None
    percentiles: list[int] | None
    maximum: int | None


@dataclass(frozen=True)
class _StatementSummary:
    total: int
    spoken: int
    unspoken: int
    sittings_with_statements: int
    days_with_statements: int
    first_day: date | None
    last_day: date | None
    mps_any: int
    mps_spoken: int
    non_mp_speakers: int
    non_mp_statements: int
    mp_statements: int
    spoken_min: int | None
    spoken_pcts: list[int] | None
    spoken_max: int | None
    unspoken_min: int | None
    unspoken_pcts: list[int] | None
    unspoken_max: int | None
    empty_count: int
    empty_example: str | None
    short_count: int
    short_example: str | None
    no_start_count: int
    no_start_example: str | None
    no_end_count: int
    no_end_example: str | None
    no_club_count: int
    no_club_example: str | None
    many_speakers_count: int
    many_speakers_example: str | None


@dataclass(frozen=True)
class _ChunkSummary:
    total: int
    minimum: int | None
    percentiles: list[int] | None
    maximum: int | None
    short_count: int
    short_example: str | None


@dataclass(frozen=True)
class _ReferenceSummary:
    sittings: int
    silent_sittings: int
    silent_sitting_example: str | None
    sitting_days: int
    silent_days: int
    silent_day_example: str | None
    prints: int
    mps: int


@dataclass(frozen=True)
class _NamedCount:
    name: str
    count: int


def build_report(conn: Conn, term: int) -> str:
    """Build the Markdown report for one term using SELECT queries only."""
    stmts = _query_statements(conn, term)
    top_speakers = _query_top_speakers(conn, term)
    chunks = _query_chunks(conn, term)
    refs = _query_references(conn, term)
    votings = _query_votings(conn, term)
    votes = _query_votes(conn, term)

    total_votings = sum(row.count for row in votings)
    total_votes = sum(row.count for row in votes)

    sections = [
        _section(
            "## Zakres",
            ("Co", "Liczba"),
            [
                ("Posiedzenia na liście", str(refs.sittings)),
                ("Posiedzenia z wypowiedziami", str(stmts.sittings_with_statements)),
                ("Dni z wypowiedziami", str(stmts.days_with_statements)),
                ("Pierwszy dzień z wypowiedziami", stmts.first_day.isoformat() if stmts.first_day else _DASH),
                ("Ostatni dzień z wypowiedziami", stmts.last_day.isoformat() if stmts.last_day else _DASH),
                ("Wypowiedzi", str(stmts.total)),
                ("Wygłoszone", str(stmts.spoken)),
                ("Niewygłoszone", str(stmts.unspoken)),
                ("Fragmenty", str(chunks.total)),
                ("Głosowania", str(total_votings)),
                ("Zapisy głosów (z nieobecnymi)", str(total_votes)),
                ("Druki (z dodatkowymi)", str(refs.prints)),
                ("Posłowie na liście (także z wygasłym mandatem)", str(refs.mps)),
            ],
        ),
        _section(
            "## Mówcy",
            ("Co", "Liczba"),
            [
                ("Osoby z listy posłów z wypowiedzią", str(stmts.mps_any)),
                ("Osoby z listy posłów z wypowiedzią wygłoszoną", str(stmts.mps_spoken)),
                ("Mówcy bez identyfikatora posła w API", str(stmts.non_mp_speakers)),
                ("Wypowiedzi mówców bez identyfikatora posła", str(stmts.non_mp_statements)),
            ],
        ),
        _section(
            "### Najczęściej zabierający głos",
            ("Mówca", "Wypowiedzi wygłoszone"),
            [(row.name, str(row.count)) for row in top_speakers],
        ),
        "Liczba wejść na mównicę, nie czas ani długość; bez prowadzenia obrad.",
        _section(
            "## Długość",
            ("Co", "Liczba", "Min", "P10", "Mediana", "P90", "P99", "Maks"),
            [
                _length_row(
                    "Wypowiedzi wygłoszone",
                    _LengthStats(stmts.spoken, stmts.spoken_min, stmts.spoken_pcts, stmts.spoken_max),
                ),
                _length_row(
                    "Wypowiedzi niewygłoszone",
                    _LengthStats(stmts.unspoken, stmts.unspoken_min, stmts.unspoken_pcts, stmts.unspoken_max),
                ),
                _length_row(
                    "Fragmenty",
                    _LengthStats(chunks.total, chunks.minimum, chunks.percentiles, chunks.maximum),
                ),
            ],
        ),
        _section(
            "## Braki i dziwne rekordy",
            ("Co", "Liczba", "Udział", "Przykład"),
            [
                _odd_row("Puste wypowiedzi", stmts.empty_count, stmts.total, stmts.empty_example),
                _odd_row("Krótkie wypowiedzi", stmts.short_count, stmts.total, stmts.short_example),
                _odd_row(
                    "Bez godziny rozpoczęcia", stmts.no_start_count, stmts.spoken, stmts.no_start_example
                ),
                _odd_row("Bez godziny zakończenia", stmts.no_end_count, stmts.spoken, stmts.no_end_example),
                _odd_row(
                    "Wypowiedzi osób z listy posłów bez znanego klubu w tym dniu",
                    stmts.no_club_count,
                    stmts.mp_statements,
                    stmts.no_club_example,
                ),
                _odd_row(
                    "Wypowiedzi z więcej niż jednym mówcą (zwykle wejście marszałka)",
                    stmts.many_speakers_count,
                    stmts.total,
                    stmts.many_speakers_example,
                ),
                _odd_row("Krótkie fragmenty", chunks.short_count, chunks.total, chunks.short_example),
                _odd_row(
                    "Posiedzenia bez wczytanych wypowiedzi (także przyszłe)",
                    refs.silent_sittings,
                    refs.sittings,
                    refs.silent_sitting_example,
                ),
                _odd_row(
                    "Wczytane dni bez żadnej wypowiedzi",
                    refs.silent_days,
                    refs.sitting_days,
                    refs.silent_day_example,
                ),
            ],
        ),
        _section(
            "## Głosowania",
            ("Rodzaj", "Liczba"),
            [(row.name, str(row.count)) for row in votings],
        ),
        _section(
            "### Zapisy głosów",
            ("Głos", "Liczba", "Udział w zapisach"),
            [(row.name, str(row.count), _share(row.count, total_votes)) for row in votes],
        ),
    ]
    return "\n\n".join(sections) + "\n"


def main() -> int:
    settings = Settings()
    try:
        with psycopg.connect(settings.database_url) as conn:
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ  # one state for all queries
            has_statements = (
                conn.execute("SELECT 1 FROM statement WHERE term = %s LIMIT 1", (settings.term,)).fetchone()
                is not None
            )
            if not has_statements:
                print(f"error: no statements found for term {settings.term}", file=sys.stderr)
                return 1
            text = build_report(conn, settings.term)
    except (OSError, ValueError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0


# --- queries ---


def _query_statements(conn: Conn, term: int) -> _StatementSummary:
    # Statement length joins all paragraphs of all segments with "\n": sum of per-segment joined lengths
    # plus one "\n" between each pair of segments that have at least one paragraph.
    with conn.cursor(row_factory=args_row(_StatementSummary)) as cur:
        row = cur.execute(
            """
            WITH seg AS (
                SELECT
                    sitting,
                    day,
                    num,
                    GREATEST(
                        0,
                        COALESCE(SUM(char_length(array_to_string(paragraphs, E'\n'))), 0)
                        + COUNT(*) FILTER (WHERE cardinality(paragraphs) > 0)
                        - 1
                    ) AS char_len,
                    COUNT(DISTINCT lower(speaker_label)) AS speaker_count
                FROM statement_segment
                WHERE term = %s
                GROUP BY sitting, day, num
            ),
            stmt AS MATERIALIZED (
                SELECT
                    s.sitting,
                    s.day,
                    s.num,
                    s.mp_id,
                    s.speaker_name,
                    s.speaker_label,
                    s.unspoken,
                    s.started_at,
                    s.ended_at,
                    COALESCE(seg.char_len, 0) AS char_len,
                    COALESCE(seg.speaker_count, 0) AS speaker_count,
                    s.mp_id IS NOT NULL AND EXISTS (
                        SELECT 1
                        FROM mp_club_membership m
                        WHERE m.term = s.term AND m.mp_id = s.mp_id AND m.during @> s.day
                    ) AS has_club
                FROM statement s
                LEFT JOIN seg
                    ON seg.sitting = s.sitting AND seg.day = s.day AND seg.num = s.num
                WHERE s.term = %s
            )
            SELECT
                COUNT(*),
                COUNT(*) FILTER (WHERE NOT unspoken),
                COUNT(*) FILTER (WHERE unspoken),
                COUNT(DISTINCT sitting),
                COUNT(DISTINCT (sitting, day)),
                MIN(day),
                MAX(day),
                COUNT(DISTINCT mp_id),
                COUNT(DISTINCT mp_id) FILTER (WHERE NOT unspoken),
                COUNT(DISTINCT COALESCE(speaker_name, speaker_label)) FILTER (WHERE mp_id IS NULL),
                COUNT(*) FILTER (WHERE mp_id IS NULL),
                COUNT(*) FILTER (WHERE mp_id IS NOT NULL),
                MIN(char_len) FILTER (WHERE NOT unspoken),
                percentile_disc(ARRAY[0.1, 0.5, 0.9, 0.99])
                    WITHIN GROUP (ORDER BY char_len) FILTER (WHERE NOT unspoken),
                MAX(char_len) FILTER (WHERE NOT unspoken),
                MIN(char_len) FILTER (WHERE unspoken),
                percentile_disc(ARRAY[0.1, 0.5, 0.9, 0.99])
                    WITHIN GROUP (ORDER BY char_len) FILTER (WHERE unspoken),
                MAX(char_len) FILTER (WHERE unspoken),
                COUNT(*) FILTER (WHERE char_len = 0),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num
                 FROM stmt WHERE char_len = 0 ORDER BY sitting, day, num LIMIT 1),
                COUNT(*) FILTER (WHERE char_len BETWEEN 1 AND 49),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num
                 FROM stmt WHERE char_len BETWEEN 1 AND 49 ORDER BY sitting, day, num LIMIT 1),
                COUNT(*) FILTER (WHERE NOT unspoken AND started_at IS NULL),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num
                 FROM stmt WHERE NOT unspoken AND started_at IS NULL ORDER BY sitting, day, num LIMIT 1),
                COUNT(*) FILTER (WHERE NOT unspoken AND ended_at IS NULL),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num
                 FROM stmt WHERE NOT unspoken AND ended_at IS NULL ORDER BY sitting, day, num LIMIT 1),
                COUNT(*) FILTER (WHERE mp_id IS NOT NULL AND NOT has_club),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num
                 FROM stmt WHERE mp_id IS NOT NULL AND NOT has_club ORDER BY sitting, day, num LIMIT 1),
                COUNT(*) FILTER (WHERE speaker_count > 1),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num
                 FROM stmt WHERE speaker_count > 1 ORDER BY sitting, day, num LIMIT 1)
            FROM stmt
            """,
            (term, term),
        ).fetchone()
    assert row is not None
    return row


def _query_top_speakers(conn: Conn, term: int) -> list[_NamedCount]:
    with conn.cursor(row_factory=args_row(_NamedCount)) as cur:
        return cur.execute(
            """
            WITH spoken AS (
                SELECT
                    s.mp_id,
                    CASE
                        WHEN s.mp_id IS NOT NULL THEN m.full_name
                        ELSE COALESCE(s.speaker_name, s.speaker_label)
                    END AS speaker
                FROM statement s
                LEFT JOIN mp m ON m.term = s.term AND m.id = s.mp_id
                WHERE s.term = %s AND NOT s.unspoken
            )
            SELECT speaker, COUNT(*) AS cnt
            FROM spoken
            GROUP BY mp_id, speaker
            ORDER BY cnt DESC, speaker COLLATE "C" ASC, mp_id ASC NULLS LAST
            LIMIT 10
            """,
            (term,),
        ).fetchall()


def _query_chunks(conn: Conn, term: int) -> _ChunkSummary:
    with conn.cursor(row_factory=args_row(_ChunkSummary)) as cur:
        row = cur.execute(
            """
            WITH c AS MATERIALIZED (
                SELECT sitting, day, num, seq, idx, char_length(text) AS char_len
                FROM chunk
                WHERE term = %s
            )
            SELECT
                COUNT(*),
                MIN(char_len),
                percentile_disc(ARRAY[0.1, 0.5, 0.9, 0.99]) WITHIN GROUP (ORDER BY char_len),
                MAX(char_len),
                COUNT(*) FILTER (WHERE char_len BETWEEN 1 AND 49),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD') || '/' || num || '/' || seq || '/' || idx
                 FROM c WHERE char_len BETWEEN 1 AND 49 ORDER BY sitting, day, num, seq, idx LIMIT 1)
            FROM c
            """,
            (term,),
        ).fetchone()
    assert row is not None
    return row


def _query_references(conn: Conn, term: int) -> _ReferenceSummary:
    with conn.cursor(row_factory=args_row(_ReferenceSummary)) as cur:
        row = cur.execute(
            """
            WITH silent_sitting AS (
                SELECT si.number
                FROM sitting si
                WHERE si.term = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM statement st
                      WHERE st.term = si.term AND st.sitting = si.number
                  )
            ),
            silent_day AS (
                SELECT sd.sitting, sd.day
                FROM sitting_day sd
                WHERE sd.term = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM statement st
                      WHERE st.term = sd.term AND st.sitting = sd.sitting AND st.day = sd.day
                  )
            )
            SELECT
                (SELECT COUNT(*) FROM sitting WHERE term = %s),
                (SELECT COUNT(*) FROM silent_sitting),
                (SELECT MIN(number)::text FROM silent_sitting),
                (SELECT COUNT(*) FROM sitting_day WHERE term = %s),
                (SELECT COUNT(*) FROM silent_day),
                (SELECT sitting || '/' || to_char(day, 'YYYY-MM-DD')
                 FROM silent_day ORDER BY sitting, day LIMIT 1),
                (SELECT COUNT(*) FROM print WHERE term = %s),
                (SELECT COUNT(*) FROM mp WHERE term = %s)
            """,
            (term, term, term, term, term, term),
        ).fetchone()
    assert row is not None
    return row


def _query_votings(conn: Conn, term: int) -> list[_NamedCount]:
    with conn.cursor(row_factory=args_row(_NamedCount)) as cur:
        return cur.execute(
            """
            SELECT kind, COUNT(*) AS cnt
            FROM voting
            WHERE term = %s
            GROUP BY kind
            ORDER BY cnt DESC, kind COLLATE "C" ASC
            """,
            (term,),
        ).fetchall()


def _query_votes(conn: Conn, term: int) -> list[_NamedCount]:
    with conn.cursor(row_factory=args_row(_NamedCount)) as cur:
        return cur.execute(
            """
            SELECT vote, COUNT(*) AS cnt
            FROM vote
            WHERE term = %s
            GROUP BY vote
            ORDER BY cnt DESC, vote COLLATE "C" ASC
            """,
            (term,),
        ).fetchall()


# --- formatting ---


def _escape(value: str) -> str:
    return _LINE_BREAK.sub(" ", value).replace("|", r"\|")


def _share(count: int, base: int) -> str:
    if base == 0:
        return "0.0%"
    share = f"{count * 100 / base:.1f}%"
    return "<0.1%" if count > 0 and share == "0.0%" else share


def _length_row(label: str, stats: _LengthStats) -> tuple[str, ...]:
    if stats.count == 0:
        return (label, "0", _DASH, _DASH, _DASH, _DASH, _DASH, _DASH)
    assert stats.minimum is not None and stats.percentiles is not None and stats.maximum is not None
    p10, median, p90, p99 = stats.percentiles
    return (
        label,
        str(stats.count),
        str(stats.minimum),
        str(p10),
        str(median),
        str(p90),
        str(p99),
        str(stats.maximum),
    )


def _odd_row(label: str, count: int, base: int, example: str | None) -> tuple[str, str, str, str]:
    return (label, str(count), _share(count, base), example if example is not None else _DASH)


def _section(heading: str, headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    header_line = "| " + " | ".join(_escape(h) for h in headers) + " |"
    separator_line = "|" + "|".join("---" for _ in headers) + "|"
    body = ["| " + " | ".join(_escape(cell) for cell in row) + " |" for row in rows]
    return "\n".join([heading, "", header_line, separator_line, *body])


if __name__ == "__main__":
    raise SystemExit(main())
