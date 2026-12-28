"""`make eval-search`: scoring a search function on the golden set. No database, no network.

Contract under test (sejm.search.evaluate):
- type Search = Callable[[str], Sequence[str]]: question text -> source ids, best first, repeats allowed
- Question(id: str, text: str, sources: tuple[str, ...]) is a frozen dataclass
- load_questions(path) -> list[Question]: fields "id", "pytanie", "zrodla" of a JSON Lines file, other fields
  are ignored. All questions in file order, also those without sources
    - ValueError naming the line (counted from 1) for invalid JSON, a missing or wrong-typed field, a repeated
      question id, a source repeated inside one question; ValueError for a file without questions
- evaluate(search, questions) -> Evaluation
    - search is called once per question that has sources, with the text as its only argument
    - only the first 10 different sources count: recall@5, recall@10 and the reciprocal rank (MRR@10)
    - means are over scored questions. ValueError when there are none
    - an exception from search is raised again with the question id in its message; the original one is
      that exception itself or in its __cause__/__context__ chain
- QuestionResult(question, recall_at_5, recall_at_10, reciprocal_rank, seconds, found): found is the number of
  different sources the search returned, at most 10
- Evaluation(results: tuple[QuestionResult, ...], skipped: tuple[str, ...]): scored questions and the ids of
  questions without sources, both in file order. Everything else follows from these two; the means are the
  properties recall_at_5, recall_at_10 and mrr_at_10
- format_report(name, evaluation) -> str: Markdown with exactly two tables, then the skipped ids
    - one line outside the tables, always there: how many scored questions got fewer than 10 different
      sources, as "<count> of <scored questions>"
    - summary: search, questions (scored ones), recall@5, recall@10, MRR@10, median time. The second row has
      the best possible recall@5 and recall@10: the mean of min(k, number of sources) / number of sources
    - questions: id, number of sources, recall@5, recall@10, position of the first hit or a dash, time
    - columns are in this order; metrics have 3 decimals; both tables write a time the same way
    - `|` and line breaks in the search name and in question ids never break the layout; no date
- main(argv) -> int: `module:function [--questions PATH]`, by default eval/pytania.jsonl in the current
  directory. 0 = scored, report on stdout; 1 = search failed, or the question file is missing, malformed or
  has nothing to score; 2 = bad arguments (returned or SystemExit(2), as argparse does). On an error: a
  message on stderr and nothing on stdout
    - a returned id that does not have the format of a source id is a failed search (1), not a miss: a chunk
      key would score 0 silently. Whether the source exists is not checked
- `make eval-search SEARCH=module:function`; without SEARCH a usage message and exit code 2

Left open on purpose: all wording (headings, messages, column names other than recall@5, recall@10 and
MRR@10), the language of the report, the unit and precision of times, the other cells of the "best possible"
row, the kind of dash, the type of the exception raised for a failed search, blank lines inside a question
file, empty strings as values, and the exit code (1 or 2) when the search module exists but fails while it
is imported.

Expected numbers are counted by hand.
"""

import dataclasses
import importlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from sejm.jsontypes import JSON
from sejm.search.evaluate import (
    Evaluation,
    Question,
    QuestionResult,
    evaluate,
    format_report,
    load_questions,
    main,
)

ROOT = Path(__file__).parent.parent.parent
GOLDEN_SET = ROOT / "eval" / "pytania.jsonl"

SOURCE_ID = re.compile(
    r"wypowiedz:\d+/\d+/\d{4}-\d{2}-\d{2}/\d+"  # term/sitting/day/number
    r"|interpelacja:\d+/\d+"  # term/number
    r"|odpowiedz:\d+/\d+/[A-Z0-9]+"  # term/interpellation/reply key
    r"|druk:\d+/\d+"  # term/number
)


# --- helpers ---


def record(id: str, text: str, *sources: str) -> dict[str, JSON]:
    """One question as in the golden set, with some of the fields the evaluation does not need."""
    return {
        "id": id,
        "pytanie": text,
        "typ": "tekstowe",
        "druki": [],
        "zrodla": [*sources],
        "odpowiedz": None,
    }


def write_lines(path: Path, lines: Sequence[str]) -> Path:
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def write_questions(path: Path, *records: JSON) -> Path:
    return write_lines(path, [json.dumps(r, ensure_ascii=False) for r in records])


def numbered(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{n}" for n in range(1, count + 1)]


def question(id: str, *sources: str) -> Question:
    return Question(id=id, text=f"text of {id}", sources=sources)


def answers(found: dict[str, list[str]]) -> Callable[[str], Sequence[str]]:
    """A search that knows the questions made by question()."""
    return lambda text: found[text.removeprefix("text of ")]


def result(
    id: str = "q001",
    *,
    sources: int = 1,
    recall_at_5: float = 1.0,
    recall_at_10: float = 1.0,
    reciprocal_rank: float = 1.0,
    seconds: float = 1.0,
    found: int = 10,
) -> QuestionResult:
    return QuestionResult(
        question=question(id, *numbered("s", sources)),
        recall_at_5=recall_at_5,
        recall_at_10=recall_at_10,
        reciprocal_rank=reciprocal_rank,
        seconds=seconds,
        found=found,
    )


def evaluation(*results: QuestionResult, skipped: tuple[str, ...] = ()) -> Evaluation:
    return Evaluation(results=results, skipped=skipped)


type Table = list[list[str]]


def lines_of(report: str) -> list[str]:
    return re.split(r"\r\n|\r|\n", report)


def tables_of(report: str) -> tuple[Table, Table]:
    """Cells of the summary and of the questions table, header first and without the separator row."""
    blocks: list[list[str]] = [[]]
    for line in lines_of(report):
        if line.startswith("|"):
            blocks[-1].append(line)
        elif blocks[-1]:
            blocks.append([])
    tables: list[Table] = []
    for block in filter(None, blocks):
        rows = [[cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]] for line in block]
        assert all(re.fullmatch(r":?-+:?", cell) for cell in rows[1]), "the second row is the separator"
        assert {len(row) for row in rows} == {6}
        tables.append([rows[0], *rows[2:]])
    summary, questions = tables
    assert len(summary) == 3, "header, the search, the best possible"
    return summary, questions


def outside_tables(report: str) -> str:
    return "\n".join(line for line in lines_of(report) if not line.startswith("|"))


# --- load_questions ---


def test_all_questions_are_loaded_in_file_order(tmp_path: Path) -> None:
    path = write_questions(
        tmp_path / "q.jsonl",
        record("q002", "Kto mówił o źródłach?", "druk:10/2", "druk:10/1"),
        record("q001", "Co z żubrami?"),
        record("q003", "Ile?", "druk:10/1"),  # the same source as in q002 is fine
    )

    questions = load_questions(path)

    assert [(q.id, q.text, list(q.sources)) for q in questions] == [
        ("q002", "Kto mówił o źródłach?", ["druk:10/2", "druk:10/1"]),
        ("q001", "Co z żubrami?", []),
        ("q003", "Ile?", ["druk:10/1"]),
    ]


def test_only_a_newline_ends_a_question(tmp_path: Path) -> None:
    """U+2028 and U+0085 are allowed inside a JSON string, but str.splitlines() cuts there."""
    text = "a\u2028b\u0085c"
    path = write_questions(tmp_path / "q.jsonl", record("q001", text))

    assert [q.text for q in load_questions(path)] == [text]


def test_question_is_immutable() -> None:
    q = question("q001")
    with pytest.raises(dataclasses.FrozenInstanceError):
        q.id = "q002"  # pyright: ignore[reportAttributeAccessIssue]


def without(key: str) -> str:
    return json.dumps({k: v for k, v in record("q900", "t", "a").items() if k != key})


def with_value(key: str, value: JSON) -> str:
    return json.dumps({**record("q900", "t", "a"), key: value})


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("{broken", id="invalid JSON"),
        pytest.param("[]", id="not an object"),
        pytest.param(without("id"), id="no id"),
        pytest.param(without("pytanie"), id="no text"),
        pytest.param(without("zrodla"), id="no sources field"),
        pytest.param(with_value("id", 900), id="id is a number"),
        pytest.param(with_value("pytanie", None), id="text is null"),
        pytest.param(with_value("zrodla", None), id="sources are null"),
        pytest.param(with_value("zrodla", "druk"), id="sources are a string"),
        pytest.param(with_value("zrodla", ["a", 1]), id="a source is a number"),
        pytest.param(with_value("zrodla", ["a", "b", "a"]), id="repeated source"),
        pytest.param(with_value("id", "q002"), id="repeated question id"),
    ],
)
def test_error_names_the_line(tmp_path: Path, line: str) -> None:
    good = [json.dumps(record(f"q00{n}", "t", "a")) for n in range(1, 7)]
    after = json.dumps(record("q901", "t", "a"))
    path = write_lines(tmp_path / "q.jsonl", [*good, line, after])

    with pytest.raises(ValueError) as e:
        load_questions(path)

    # the path is removed, because pytest numbers its temporary directories
    assert re.search(r"\b7\b", str(e.value).replace(str(path), "")), str(e.value)


@pytest.mark.parametrize("content", ["", "\n"])
def test_file_without_questions_is_an_error(tmp_path: Path, content: str) -> None:
    path = tmp_path / "q.jsonl"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError):
        load_questions(path)


def test_golden_set() -> None:
    questions = load_questions(GOLDEN_SET)

    assert len({q.id for q in questions}) == len(questions)
    assert sum(1 for q in questions if q.sources) >= 24
    assert [s for q in questions for s in q.sources if not SOURCE_ID.fullmatch(s)] == []


# --- evaluate ---


def test_search_gets_only_the_text_and_only_for_questions_with_sources() -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def search(*args: object, **kwargs: object) -> list[str]:
        calls.append((args, kwargs))
        return []

    evaluate(search, [question("q001", "a"), question("q002"), question("q003", "b", "c")])

    assert sorted(calls, key=repr) == [(("text of q001",), {}), (("text of q003",), {})]


def test_scores_and_their_means() -> None:
    questions = [question("q003", "a"), question("q009"), question("q001", "b1", "b2")]
    questions += [question("q002", "c1", "c2", "c3", "c4"), question("q004")]
    search = answers(
        {
            "q003": ["x", "a"],
            "q001": ["b1", *numbered("x", 5), "b2"],  # b2 at position 7
            "q002": [*numbered("x", 9), "c1"],  # c1 at position 10
        }
    )

    scored = evaluate(search, questions)

    assert [r.question for r in scored.results] == [questions[0], questions[2], questions[3]]
    assert [r.recall_at_5 for r in scored.results] == pytest.approx([1.0, 0.5, 0.0])
    assert [r.recall_at_10 for r in scored.results] == pytest.approx([1.0, 1.0, 0.25])
    assert [r.reciprocal_rank for r in scored.results] == pytest.approx([0.5, 1.0, 0.1])
    assert list(scored.skipped) == ["q009", "q004"]
    # 3 scored questions; the 2 skipped ones are neither zeros nor part of the denominator
    assert scored.recall_at_5 == pytest.approx(0.5)  # (1 + 0.5 + 0) / 3
    assert scored.recall_at_10 == pytest.approx(0.75)  # (1 + 1 + 0.25) / 3
    assert scored.mrr_at_10 == pytest.approx(1.6 / 3)  # (0.5 + 1 + 0.1) / 3


@pytest.mark.parametrize(
    ("found", "recall_at_5", "recall_at_10", "reciprocal_rank"),
    [
        pytest.param([*numbered("x", 9), "a"], 0.0, 1.0, 0.1, id="position 10"),
        pytest.param([*numbered("x", 10), "a"], 0.0, 0.0, 0.0, id="position 11"),
        # 9 different sources in 18 places, so the hit is the 10th different one
        pytest.param([*numbered("x", 9) * 2, "a"], 0.0, 1.0, 0.1, id="position 10 after repeats"),
        pytest.param([*numbered("x", 10) * 2, "a"], 0.0, 0.0, 0.0, id="position 11 after repeats"),
        pytest.param([*["x"] * 12, "a"], 1.0, 1.0, 0.5, id="position 2 after repeats"),
        pytest.param([], 0.0, 0.0, 0.0, id="nothing found"),
    ],
)
def test_only_the_first_10_different_sources_count(
    found: list[str], recall_at_5: float, recall_at_10: float, reciprocal_rank: float
) -> None:
    [r] = evaluate(answers({"q001": found}), [question("q001", "a")]).results

    assert (r.recall_at_5, r.recall_at_10) == pytest.approx((recall_at_5, recall_at_10))
    assert r.reciprocal_rank == pytest.approx(reciprocal_rank)


@pytest.mark.parametrize(
    ("found", "count"),
    [
        pytest.param([], 0, id="nothing"),
        pytest.param(["x", "y", "x", "x"], 2, id="repeats count once"),
        pytest.param(numbered("x", 9) * 2, 9, id="9 different in 18 places"),
        pytest.param(numbered("x", 10), 10, id="10"),
        pytest.param(numbered("x", 11), 10, id="at most 10"),
    ],
)
def test_number_of_different_sources_is_kept(found: list[str], count: int) -> None:
    [r] = evaluate(answers({"q001": found}), [question("q001", "a")]).results

    assert r.found == count


def test_time_is_measured_in_seconds() -> None:
    """Only bounds that hold on any machine: a question cannot take longer than the whole evaluation."""
    start = time.perf_counter()
    scored = evaluate(answers({"q001": ["a"], "q002": ["a"]}), [question("q001", "a"), question("q002", "a")])
    elapsed = time.perf_counter() - start

    assert len(scored.results) == 2
    # the extra second allows for another clock in the implementation
    assert all(0 <= r.seconds <= elapsed + 1 for r in scored.results)


@pytest.mark.parametrize("questions", [[], [question("q001"), question("q002")]], ids=["none", "no sources"])
def test_nothing_to_score_is_an_error(questions: list[Question]) -> None:
    with pytest.raises(ValueError):
        evaluate(lambda text: [], questions)


def test_failed_search_names_the_question_and_keeps_the_cause() -> None:
    original = LookupError("index is missing")
    calls: list[str] = []

    def search(text: str) -> list[str]:
        calls.append(text)
        if text == "text of q002":
            raise original
        return ["a"]

    with pytest.raises(Exception) as e:
        evaluate(search, [question("q001", "a"), question("q002", "a")])

    assert "q002" in str(e.value)
    assert "q001" not in str(e.value)
    assert "LookupError" in str(e.value), "KeyError or AssertionError say little without their name"
    chain: list[BaseException] = []
    link: BaseException | None = e.value
    while link is not None:
        chain.append(link)
        link = link.__cause__ or link.__context__
    assert original in chain
    assert calls == ["text of q001", "text of q002"], "a failed search is not tried again"


# --- format_report ---


def test_summary_row() -> None:
    scored = evaluation(
        result("q001", recall_at_5=1.0, recall_at_10=1.0, reciprocal_rank=0.5),
        result("q002", recall_at_5=0.0, recall_at_10=1.0, reciprocal_rank=1 / 6),
        result("q003", recall_at_5=0.0, recall_at_10=0.0, reciprocal_rank=0.0),
        skipped=("q004", "q005"),
    )

    header, row, _ = tables_of(format_report("pkg.mod:find", scored))[0]

    assert header[2:5] == ["recall@5", "recall@10", "MRR@10"]
    # recall@5: 1/3; recall@10: 2/3; MRR: (1/2 + 1/6 + 0) / 3 = (4/6) / 3 = 2/9
    assert row[:5] == ["pkg.mod:find", "3", "0.333", "0.667", "0.222"]


def test_best_possible_recall_with_more_sources_than_k() -> None:
    scored = evaluation(result("q001", sources=1), result("q002", sources=8), result("q003", sources=20))

    best = tables_of(format_report("m:f", scored))[0][2]

    # recall@5: (1/1 + 5/8 + 5/20) / 3 = 1.875 / 3; recall@10: (1 + 1 + 10/20) / 3 = 2.5 / 3
    assert best[2:4] == ["0.625", "0.833"]


def test_one_row_per_scored_question() -> None:
    scored = evaluation(
        result("q003", sources=3, recall_at_5=1 / 3, recall_at_10=2 / 3, reciprocal_rank=1 / 3),
        result("q001", sources=12, recall_at_5=0.0, recall_at_10=1 / 12, reciprocal_rank=1 / 7),
        result("q002", sources=1, recall_at_5=0.0, recall_at_10=1.0, reciprocal_rank=1 / 10),
        skipped=("q009",),
    )

    header, *rows = tables_of(format_report("m:f", scored))[1]

    assert header[2:4] == ["recall@5", "recall@10"]
    assert [row[:5] for row in rows] == [
        ["q003", "3", "0.333", "0.667", "3"],
        ["q001", "12", "0.000", "0.083", "7"],
        ["q002", "1", "0.000", "1.000", "10"],
    ]


def test_question_without_a_hit_has_a_dash() -> None:
    scored = evaluation(result(recall_at_5=0.0, recall_at_10=0.0, reciprocal_rank=0.0))

    [_, row] = tables_of(format_report("m:f", scored))[1]

    assert row[2:4] == ["0.000", "0.000"]
    assert row[4] in {"-", "–", "—"}  # noqa: RUF001


@pytest.mark.parametrize(
    ("seconds", "median"),
    [
        pytest.param([9.0, 1.0, 2.0], 2.0, id="odd: the middle one, not the mean 4"),
        pytest.param([9.0, 1.0, 4.0, 2.0], 3.0, id="even: (2 + 4) / 2, not the mean 4"),
    ],
)
def test_summary_has_the_median_time(seconds: list[float], median: float) -> None:
    def times(*values: float) -> tuple[str, list[str]]:
        results = [result(f"q{n}", seconds=value) for n, value in enumerate(values)]
        summary, questions = tables_of(format_report("m:f", evaluation(*results)))
        return summary[1][5], [row[5] for row in questions[1:]]

    in_summary, in_questions = times(*seconds)

    assert in_summary == times(median)[1][0]
    assert in_questions == [times(value)[1][0] for value in seconds]
    assert all(re.search(r"\d", cell) for cell in in_questions)
    assert len(set(in_questions)) == len(seconds)


def test_skipped_questions_are_listed_after_the_tables() -> None:
    report = format_report("m:f", evaluation(result("q001"), skipped=("q007", "q005")))

    last_row = max(n for n, line in enumerate(lines_of(report)) if line.startswith("|"))
    tail = "\n".join(lines_of(report)[last_row + 1 :])
    assert re.findall(r"q\d{3}", tail) == ["q007", "q005"]
    assert re.findall(r"q\d{3}", outside_tables(report)) == ["q007", "q005"]


@pytest.mark.parametrize("odd", ["a|b", "a\nb", "a\r\nb", "a\rb", "a\n| b |", "a\n\n# b"])
def test_text_from_outside_does_not_break_the_layout(odd: str) -> None:
    plain = format_report("m:f", evaluation(result("q001"), result("q002"), skipped=("q003", "q004")))
    report = format_report(odd, evaluation(result(odd), result("q002"), skipped=(odd, "q004")))

    assert len(lines_of(report)) == len(lines_of(plain))
    summary, questions = tables_of(report)
    assert [len(summary), len(questions)] == [3, 3]
    for cell in (summary[1][0], questions[1][0]):
        assert cell.startswith("a")
        assert "b" in cell, "the text is kept, only its line breaks and pipes are changed"
    assert summary[1][1] == "2"
    assert questions[2][0] == "q002"


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        pytest.param([9, 10, 0], "2 of 3", id="some"),
        pytest.param([10, 10], "0 of 2", id="none"),
    ],
)
def test_report_counts_questions_with_fewer_than_10_sources(found: list[int], expected: str) -> None:
    results = [result(f"q{n}", found=count) for n, count in enumerate(found)]

    report = outside_tables(format_report("m:f", evaluation(*results, skipped=("q009",))))

    assert re.findall(r"\b\d+ of \d+\b", report) == [expected]


def test_report_has_no_date() -> None:
    scored = evaluation(result("q001"), skipped=("q002",))
    report = format_report("m:f", scored)

    assert report == format_report("m:f", scored)
    assert not re.search(r"\b20\d{2}\b|\d{1,2}[.:/-]\d{2}[.:/-]\d{2}", report)


# --- main ---

FAKE_MODULE = """
NOT_CALLABLE = 7

def find(text):
    return {"first": ["druk:10/9", "druk:10/1"], "second": ["druk:10/2"]}.get(text, [])

def broken(text):
    if text == "second":
        raise LookupError("index is missing")
    return []

def chatty(text):
    print("loading model")
    return find(text)

def chatty_and_broken(text):
    print("loading model")
    return broken(text)

def one_string(text):
    return "druk:10/1"

def rows(text):
    return [("druk:10/1",)]

def every_kind(text):
    return [
        "wypowiedz:10/43/2025-10-15/264",
        "interpelacja:10/10945",
        "odpowiedz:10/19937/DYWJ4Q",
        "druk:10/703",
        "druk:10/1010-A",
        "druk:10/1000-001",
        "druk:10/1000-s",
    ]
"""


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Name of an importable module with search functions, in a package of its own."""
    package = tmp_path / "modules" / "fake_eval_search"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "searches.py").write_text(FAKE_MODULE, encoding="utf-8")
    monkeypatch.setattr(sys, "path", [str(package.parent), *sys.path])
    importlib.invalidate_caches()
    for name in ("fake_eval_search", "fake_eval_search.searches"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return "fake_eval_search.searches"


@pytest.fixture
def questions_file(tmp_path: Path) -> str:
    path = tmp_path / "questions.jsonl"
    write_questions(
        path,
        record("q001", "first", "druk:10/1"),
        record("q002", "second", "druk:10/2", "druk:10/3"),
        record("q003", "?"),
    )
    return str(path)


def exit_code(argv: list[str]) -> object:
    """argparse leaves with SystemExit; for the caller of the command it is the same."""
    try:
        return main(argv)
    except SystemExit as e:
        return e.code


def assert_failed_with_a_message(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip()
    return captured.err


def test_main_prints_the_report(fake: str, questions_file: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([f"{fake}:find", "--questions", questions_file]) == 0

    report = capsys.readouterr().out
    summary, questions = tables_of(report)
    # recall: (1 + 1/2) / 2 at 5 and at 10; MRR: (1/2 + 1) / 2
    assert summary[1][:5] == [f"{fake}:find", "2", "0.750", "0.750", "0.750"]
    assert [row[:5] for row in questions[1:]] == [
        ["q001", "1", "1.000", "1.000", "2"],
        ["q002", "2", "0.500", "0.500", "1"],
    ]
    assert "q003" in outside_tables(report)


def test_main_uses_the_golden_set_by_default(
    fake: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(ROOT)

    assert main([f"{fake}:find"]) == 0

    _, questions = tables_of(capsys.readouterr().out)
    assert [row[0] for row in questions[1:]] == [q.id for q in load_questions(GOLDEN_SET) if q.sources]


def test_main_with_a_failing_search_exits_1(
    fake: str, questions_file: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert exit_code([f"{fake}:broken", "--questions", questions_file]) == 1
    assert "q002" in assert_failed_with_a_message(capsys)


@pytest.mark.parametrize("function", ["one_string", "rows"])
def test_main_rejects_a_result_that_is_not_a_list_of_ids(
    fake: str, questions_file: str, function: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both would score 0 silently: a string gives its characters, a database row never equals an id."""
    assert exit_code([f"{fake}:{function}", "--questions", questions_file]) == 1
    assert "q001" in assert_failed_with_a_message(capsys)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("wypowiedz:10/43/2025-10-15/264/0/3", id="chunk key of a statement"),
        pytest.param("interpelacja:10/10945/2", id="chunk key of an interpellation"),
        pytest.param("wypowiedz:10/43/264", id="no day"),
        pytest.param("10/10945", id="no kind"),
        pytest.param("statement:10/43/2025-10-15/264", id="unknown kind"),
        pytest.param(" druk:10/703", id="space before"),
        pytest.param("druk:10/703\n", id="line break after"),
        pytest.param("", id="empty"),
    ],
)
def test_main_rejects_an_id_in_a_wrong_format(
    fake: str,
    questions_file: str,
    bad: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The good id before it scores, so only the format can stop the evaluation."""
    module = importlib.import_module(fake)
    monkeypatch.setattr(module, "find", answers({"first": ["druk:10/1", bad]}))

    assert exit_code([f"{fake}:find", "--questions", questions_file]) == 1

    message = assert_failed_with_a_message(capsys)
    assert "q001" in message
    assert repr(bad) in message, "the message shows the id"


def test_main_accepts_every_kind_of_source_id(
    fake: str, questions_file: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([f"{fake}:every_kind", "--questions", questions_file]) == 0
    assert "2 of 2" in outside_tables(capsys.readouterr().out), "7 sources for both questions"


def test_output_of_the_search_stays_out_of_the_report(
    fake: str, questions_file: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([f"{fake}:chatty", "--questions", questions_file]) == 0
    captured = capsys.readouterr()
    assert "loading model" not in captured.out
    assert "loading model" in captured.err

    assert exit_code([f"{fake}:chatty_and_broken", "--questions", questions_file]) == 1
    assert_failed_with_a_message(capsys)


def test_module_that_fails_on_import_shows_the_kind_of_error(
    fake: str, tmp_path: Path, questions_file: str, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "modules" / "fake_eval_search" / "no_settings.py"
    broken.write_text('print("loading")\n{}["DATABASE"]\n', encoding="utf-8")

    assert exit_code(["fake_eval_search.no_settings:find", "--questions", questions_file]) in {1, 2}
    assert "KeyError" in assert_failed_with_a_message(capsys)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing file"),
        pytest.param("", id="empty file"),
        pytest.param("{broken\n", id="invalid JSON"),
        pytest.param(json.dumps(record("q001", "first")) + "\n", id="nothing to score"),
    ],
)
def test_main_with_a_bad_question_file_exits_1(
    fake: str, tmp_path: Path, content: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.jsonl"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    assert exit_code([f"{fake}:find", "--questions", str(path)]) == 1
    assert_failed_with_a_message(capsys)


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("{fake}", id="no function"),
        pytest.param("{fake}:", id="empty function"),
        pytest.param(":find", id="empty module"),
        pytest.param("", id="empty"),
        pytest.param("no_such_module_for_eval:find", id="unknown module"),
        pytest.param("{fake}.nothing:find", id="unknown submodule"),
        pytest.param("{fake}:nothing", id="unknown function"),
        pytest.param("{fake}:NOT_CALLABLE", id="not callable"),
    ],
)
def test_main_with_a_bad_search_exits_2(
    fake: str, questions_file: str, target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert exit_code([target.format(fake=fake), "--questions", questions_file]) == 2
    assert_failed_with_a_message(capsys)


@pytest.mark.parametrize(
    "extra", [["--no-such-option"], ["{fake}:find", "second"], ["{fake}:find", "--questions"]]
)
def test_main_with_bad_arguments_exits_2(
    fake: str, extra: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert exit_code([arg.format(fake=fake) for arg in extra]) == 2
    assert_failed_with_a_message(capsys)


def test_main_without_arguments_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert exit_code([]) == 2
    assert_failed_with_a_message(capsys)


def test_running_the_module_gives_the_report_and_the_exit_code(
    fake: str, questions_file: str, tmp_path: Path
) -> None:
    def run(function: str) -> subprocess.CompletedProcess[str]:
        path = os.pathsep.join(filter(None, [str(tmp_path / "modules"), os.environ.get("PYTHONPATH")]))
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "sejm.search.evaluate",
                f"{fake}:{function}",
                "--questions",
                questions_file,
            ],
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": path},
            capture_output=True,
            encoding="utf-8",
            check=False,
        )

    scored = run("find")
    assert scored.returncode == 0, scored.stderr
    assert tables_of(scored.stdout)[0][1][0] == f"{fake}:find"
    for function, code in (("broken", 1), ("nothing", 2)):
        failed = run(function)
        assert (failed.returncode, failed.stdout) == (code, "")
        assert failed.stderr.strip()


# --- make eval-search ---


def make(*args: str, path: str = os.environ["PATH"]) -> subprocess.CompletedProcess[str]:
    # variables of an outer make (`make test`) and an exported SEARCH would change the result
    hidden = {"SEARCH", "MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES"}
    env = {key: value for key, value in os.environ.items() if key not in hidden}
    return subprocess.run(
        ["make", *args],
        cwd=ROOT,
        env={**env, "PATH": path},
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def test_make_eval_search_runs_the_module_with_the_value() -> None:
    dry_run = make("-n", "eval-search", "SEARCH=a:b")

    assert dry_run.returncode == 0, dry_run.stderr
    command = r"""^@?uv run python -m sejm\.search\.evaluate (["']?)a:b\1$"""
    assert re.search(command, dry_run.stdout, re.MULTILINE), dry_run.stdout


def test_make_eval_search_without_search_prints_usage(tmp_path: Path) -> None:
    """Exit code 2 alone proves little: make returns it for any error, also for an unknown target."""
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\necho uv was started\n", encoding="utf-8")
    uv.chmod(0o755)

    failed = make("eval-search", path=f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    output = failed.stdout + failed.stderr
    assert failed.returncode == 2
    assert "usage: make eval-search SEARCH=" in output
    assert "uv was started" not in output


def test_make_eval_search_is_a_phony_target_with_a_description() -> None:
    assert re.search(r"^ +eval-search +\S", make("help").stdout, re.MULTILINE)
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^\.PHONY:.*\beval-search\b", makefile, re.MULTILINE)
