"""Evaluate a search function on a golden set of questions. No database, no network.

The contract is defined by tests/search/test_evaluate.py.
Run: python -m sejm.search.evaluate module:function [--questions PATH] (make eval-search).
"""

import argparse
import contextlib
import importlib
import json
import re
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean, median
from typing import TypeGuard

from sejm.jsontypes import JSON
from sejm.search.metrics import recall_at_k, reciprocal_rank

# Returns source ids (search_source.source_id), not chunk keys. Ask for enough chunks to get 10 different
# sources, because fewer lower the score.
type Search = Callable[[str], Sequence[str]]

_DEFAULT_QUESTIONS = Path("eval/pytania.jsonl")
_CUTOFF = 10
_DASH = "\N{EN DASH}"
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_MISSING = object()
_SOURCE_ID = re.compile(
    r"wypowiedz:\d+/\d+/\d{4}-\d{2}-\d{2}/\d+"  # term/sitting/day/number
    r"|interpelacja:\d+/\d+"  # term/number
    r"|odpowiedz:\d+/\d+/[A-Z0-9]+"  # term/interpellation/reply key
    r"|druk:\d+/\d+(-[A-Za-z0-9]+)?",  # term/number, also 1010-A and 1000-001
    re.ASCII,
)


class _UsageError(Exception):
    """CLI argument or target specification error that maps to exit code 2."""


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class QuestionResult:
    question: Question
    recall_at_5: float
    recall_at_10: float
    reciprocal_rank: float
    seconds: float
    found: int  # different sources returned, at most 10


@dataclass(frozen=True)
class Evaluation:
    results: tuple[QuestionResult, ...]
    skipped: tuple[str, ...]

    @property
    def recall_at_5(self) -> float:
        return fmean(r.recall_at_5 for r in self.results)

    @property
    def recall_at_10(self) -> float:
        return fmean(r.recall_at_10 for r in self.results)

    @property
    def mrr_at_10(self) -> float:
        return fmean(r.reciprocal_rank for r in self.results)


def load_questions(path: Path | str) -> list[Question]:
    """Load all questions from a JSON Lines file in file order, including those without sources."""
    file_path = Path(path)
    questions: list[Question] = []
    seen_ids: set[str] = set()

    # Iterating the file object only splits on ASCII newlines, not U+2028/U+0085 inside JSON strings.
    with file_path.open(encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            question = _parse_question(line, file_path, line_no)
            if question.id in seen_ids:
                raise ValueError(f"{file_path}:{line_no}: duplicate question id {question.id!r}")
            seen_ids.add(question.id)
            questions.append(question)

    if not questions:
        raise ValueError(f"{file_path}: file contains no questions")
    return questions


def evaluate(search: Search, questions: Iterable[Question]) -> Evaluation:
    """Run search on each question with sources and score recall@5, recall@10 and MRR@10."""
    results: list[QuestionResult] = []
    skipped: list[str] = []

    for question in questions:
        if not question.sources:
            skipped.append(question.id)
            continue

        start = time.perf_counter()
        try:
            found = search(question.text)
        except Exception as e:
            raise RuntimeError(f"search failed on question {question.id}: {type(e).__name__}: {e}") from e
        seconds = time.perf_counter() - start

        # Cap at 10 distinct sources so MRR@10 compares searches of different return lengths fairly.
        top_10 = _first_distinct(found, _CUTOFF)
        results.append(
            QuestionResult(
                question=question,
                recall_at_5=recall_at_k(top_10, question.sources, 5),
                recall_at_10=recall_at_k(top_10, question.sources, 10),
                reciprocal_rank=reciprocal_rank(top_10, question.sources),
                seconds=seconds,
                found=len(top_10),
            )
        )

    if not results:
        raise ValueError("no questions with sources to evaluate")
    return Evaluation(results=tuple(results), skipped=tuple(skipped))


def format_report(name: str, evaluation: Evaluation) -> str:
    """Format an evaluation as a deterministic Markdown report: two tables, short results, skipped ids."""
    scored_count = len(evaluation.results)
    median_time = median(r.seconds for r in evaluation.results)
    best_at_5 = _best_possible_recall(evaluation.results, 5)
    best_at_10 = _best_possible_recall(evaluation.results, 10)

    summary = _table(
        "## Summary",
        ("Search", "Questions", "recall@5", "recall@10", "MRR@10", "Median time"),
        [
            (
                name,
                str(scored_count),
                f"{evaluation.recall_at_5:.3f}",
                f"{evaluation.recall_at_10:.3f}",
                f"{evaluation.mrr_at_10:.3f}",
                _format_time(median_time),
            ),
            (
                "Best possible",
                _DASH,
                f"{best_at_5:.3f}",
                f"{best_at_10:.3f}",
                _DASH,
                _DASH,
            ),
        ],
    )

    short_count = sum(1 for r in evaluation.results if r.found < _CUTOFF)
    short_line = f"Fewer than {_CUTOFF} different sources returned: {short_count} of {scored_count} questions"

    per_question = _table(
        "## Questions",
        ("Question", "Sources", "recall@5", "recall@10", "First hit", "Time"),
        [
            (
                r.question.id,
                str(len(r.question.sources)),
                f"{r.recall_at_5:.3f}",
                f"{r.recall_at_10:.3f}",
                _format_first_hit(r.reciprocal_rank),
                _format_time(r.seconds),
            )
            for r in evaluation.results
        ],
    )

    if evaluation.skipped:
        skipped_list = ", ".join(_escape(qid) for qid in evaluation.skipped)
        skipped_line = f"Skipped ({len(evaluation.skipped)}): {skipped_list}"
    else:
        skipped_line = "Skipped: none"

    return "\n\n".join([summary, short_line, per_question, skipped_line]) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sejm.search.evaluate",
        description="Evaluate a search function on a golden set of questions.",
    )
    parser.add_argument("search", metavar="module:function", help="Search function to evaluate")
    parser.add_argument(
        "--questions",
        type=Path,
        default=_DEFAULT_QUESTIONS,
        help=f"Path to the JSONL questions file (default: {_DEFAULT_QUESTIONS})",
    )
    args = parser.parse_args(argv)
    search_spec: str = args.search
    questions_path: Path = args.questions

    try:
        with contextlib.redirect_stdout(sys.stderr):  # stdout is only for the report
            search = _load_search(search_spec)
    except _UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    try:
        questions = load_questions(questions_path)
        with contextlib.redirect_stdout(sys.stderr):
            scored = evaluate(search, questions)
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    sys.stdout.write(format_report(search_spec, scored))
    return 0


# --- helpers ---


def _parse_question(line: str, path: Path, line_no: int) -> Question:
    try:
        data: JSON = json.loads(line)
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}:{line_no}: invalid JSON: {e.msg}") from e

    if not isinstance(data, dict):
        raise ValueError(f"{path}:{line_no}: expected a JSON object")

    qid = data.get("id")
    if not isinstance(qid, str):
        raise ValueError(f"{path}:{line_no}: 'id' must be a string")

    text = data.get("pytanie")
    if not isinstance(text, str):
        raise ValueError(f"{path}:{line_no}: 'pytanie' must be a string")

    raw_sources = data.get("zrodla")
    if not isinstance(raw_sources, list):
        raise ValueError(f"{path}:{line_no}: 'zrodla' must be a list of strings")

    sources: list[str] = []
    seen_sources: set[str] = set()
    for item in raw_sources:
        if not isinstance(item, str):
            raise ValueError(f"{path}:{line_no}: 'zrodla' entries must be strings")
        if item in seen_sources:
            raise ValueError(f"{path}:{line_no}: duplicate source {item!r}")
        seen_sources.add(item)
        sources.append(item)

    return Question(id=qid, text=text, sources=tuple(sources))


def _first_distinct(sources: Iterable[str], limit: int) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for source in sources:
        if source not in seen:
            seen.add(source)
            unique.append(source)
            if len(unique) == limit:
                break
    return unique


def _load_search(spec: str) -> Search:
    module_name, sep, func_name = spec.partition(":")
    if (
        not sep
        or not module_name
        or not func_name
        or not all(part.isidentifier() for part in module_name.split("."))
        or not func_name.isidentifier()
    ):
        raise _UsageError(f"invalid search target {spec!r}; expected 'module:function'")

    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as e:
        if _is_missing_target_module(e, module_name):
            raise _UsageError(f"unknown module {module_name!r}") from e
        raise ImportError(f"failed to import {module_name!r}: {e}") from e
    except Exception as e:
        raise RuntimeError(f"failed to import {module_name!r}: {type(e).__name__}: {e}") from e

    attr: object = getattr(module, func_name, _MISSING)
    if attr is _MISSING:
        raise _UsageError(f"module {module_name!r} has no attribute {func_name!r}")
    if not _is_callable(attr):
        raise _UsageError(f"{spec!r} is not callable")

    def search(text: str) -> list[str]:
        result = attr(text)
        if not _is_list_or_tuple(result):
            raise TypeError(
                f"search {spec!r} must return a list or tuple of strings, got {type(result).__name__}"
            )
        sources: list[str] = []
        for item in result:
            if not isinstance(item, str):
                raise TypeError(f"search {spec!r} returned non-string item of type {type(item).__name__}")
            if not _SOURCE_ID.fullmatch(item):
                raise ValueError(f"search {spec!r} returned {item!r}, which is not a source id")
            sources.append(item)
        return sources

    return search


def _is_missing_target_module(exc: ModuleNotFoundError, module_name: str) -> bool:
    """True only when module_name (or a parent package) itself is missing, not an inner import."""
    missing = exc.name
    if missing is None:
        return False
    return missing == module_name or module_name.startswith(f"{missing}.")


def _is_callable(value: object) -> TypeGuard[Callable[..., object]]:
    return callable(value)


def _is_list_or_tuple(value: object) -> TypeGuard[list[object] | tuple[object, ...]]:
    return isinstance(value, (list, tuple))


def _best_possible_recall(results: Sequence[QuestionResult], k: int) -> float:
    return fmean(min(k, len(r.question.sources)) / len(r.question.sources) for r in results)


def _format_first_hit(rank_reciprocal: float) -> str:
    if rank_reciprocal <= 0:
        return _DASH
    return str(round(1.0 / rank_reciprocal))


def _format_time(seconds: float) -> str:
    return f"{seconds:.3f} s"


def _escape(value: str) -> str:
    return _LINE_BREAK.sub(" ", value).replace("|", r"\|")


def _table(heading: str, headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    header_line = "| " + " | ".join(_escape(h) for h in headers) + " |"
    separator_line = "|" + "|".join("---" for _ in headers) + "|"
    body = ["| " + " | ".join(_escape(cell) for cell in row) + " |" for row in rows]
    return "\n".join([heading, "", header_line, separator_line, *body])


if __name__ == "__main__":
    raise SystemExit(main())
