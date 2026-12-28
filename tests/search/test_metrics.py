"""Search quality metrics: recall@k and MRR. Pure functions, no database.

Contract under test (sejm.search.metrics):
- recall_at_k(found, expected, k) -> float
    - found: source ids in the order the search returned them; expected: the sources of the question
    - the share of the expected sources that are among the first k found ones. The denominator is always the
      number of expected sources, so with more than k of them the result cannot reach 1.0
- reciprocal_rank(found, expected) -> float
    - 1 / position of the first expected source, counted from 1; 0.0 when there is none
- mean_reciprocal_rank(results) -> float
    - results: one (found, expected) pair per question; the mean of their reciprocal ranks
- a source found again (two chunks of one statement) counts once, at its first position, and does not take a
  place: positions and k count different sources
- expected sources are a set: their order and repetitions do not matter
- ValueError when k < 1, when expected is empty (a question without sources cannot be scored, and 0 or 1 would
  distort the mean), and when results is empty

Every expected value below is counted by hand, not computed by the code under test.
"""

import pytest

from sejm.search.metrics import mean_reciprocal_rank, recall_at_k, reciprocal_rank

# --- recall@k ---


@pytest.mark.parametrize(
    ("found", "expected", "k", "result"),
    [
        pytest.param(["a", "x", "y"], ["a"], 1, 1.0, id="hit at position 1"),
        pytest.param(["x", "y", "z"], ["a"], 3, 0.0, id="no hit"),
        pytest.param([], ["a"], 5, 0.0, id="nothing found"),
        pytest.param(["x", "y", "a"], ["a"], 3, 1.0, id="hit exactly at k"),
        pytest.param(["x", "y", "a"], ["a"], 2, 0.0, id="hit just after k"),
        pytest.param(["a", "x", "b", "y"], ["a", "b", "c", "d"], 4, 0.5, id="2 of 4 sources"),
        pytest.param(["a", "x", "b", "y"], ["a", "b", "c", "d"], 2, 0.25, id="1 of 4 sources in the first 2"),
        pytest.param(["a", "b"], ["a", "b", "c", "d", "e"], 2, 0.4, id="more sources than k"),
        pytest.param(["a", "x"], ["a", "b"], 10, 0.5, id="fewer results than k"),
    ],
)
def test_recall_at_k(found: list[str], expected: list[str], k: int, result: float) -> None:
    assert recall_at_k(found, expected, k) == pytest.approx(result)


def test_recall_does_not_depend_on_the_order_inside_the_first_k() -> None:
    assert recall_at_k(["a", "x", "b"], ["a", "b"], 3) == pytest.approx(1.0)
    assert recall_at_k(["x", "b", "a"], ["a", "b"], 3) == pytest.approx(1.0)


def test_repeated_source_is_one_hit_in_recall() -> None:
    assert recall_at_k(["a", "a", "a"], ["a", "b"], 3) == pytest.approx(0.5)


def test_repeated_source_does_not_use_up_k() -> None:
    # different sources in order: x, a, b
    found = ["x", "x", "a", "x", "b"]
    assert recall_at_k(found, ["a", "b"], 1) == pytest.approx(0.0)
    assert recall_at_k(found, ["a", "b"], 2) == pytest.approx(0.5)
    assert recall_at_k(found, ["a", "b"], 3) == pytest.approx(1.0)


def test_repeated_expected_source_counts_once() -> None:
    assert recall_at_k(["a"], ["a", "a", "b"], 1) == pytest.approx(0.5)


@pytest.mark.parametrize("k", [0, -1])
def test_recall_needs_a_positive_k(k: int) -> None:
    with pytest.raises(ValueError):
        recall_at_k(["a"], ["a"], k)


def test_recall_needs_expected_sources() -> None:
    with pytest.raises(ValueError):
        recall_at_k(["a"], [], 5)


# --- reciprocal rank and its mean ---


@pytest.mark.parametrize(
    ("found", "expected", "result"),
    [
        pytest.param(["a", "x", "y"], ["a"], 1.0, id="hit at position 1"),
        pytest.param(["x", "a", "y"], ["a"], 0.5, id="hit at position 2"),
        pytest.param(["x", "y", "z", "a"], ["a"], 0.25, id="hit at position 4"),
        pytest.param(["x", "y"], ["a"], 0.0, id="no hit"),
        pytest.param([], ["a"], 0.0, id="nothing found"),
        pytest.param(["x", "b", "a"], ["a", "b"], 0.5, id="only the first hit counts"),
        pytest.param(["x", "x", "y", "a"], ["a"], 1 / 3, id="a repeated source takes one position"),
    ],
)
def test_reciprocal_rank(found: list[str], expected: list[str], result: float) -> None:
    assert reciprocal_rank(found, expected) == pytest.approx(result)


def test_reciprocal_rank_looks_at_the_whole_list() -> None:
    found = [f"x{n}" for n in range(19)] + ["a"]
    assert reciprocal_rank(found, ["a"]) == pytest.approx(0.05)


def test_reciprocal_rank_needs_expected_sources() -> None:
    with pytest.raises(ValueError):
        reciprocal_rank(["a"], [])


def test_mrr_is_the_mean_over_questions_and_a_miss_counts_as_zero() -> None:
    results = [
        (["a", "x"], ["a"]),  # 1
        (["x", "a"], ["a"]),  # 1/2
        (["x", "y", "z", "b"], ["a", "b"]),  # 1/4
        (["x", "y"], ["a"]),  # 0
    ]
    # (1 + 1/2 + 1/4 + 0) / 4 = 1.75 / 4
    assert mean_reciprocal_rank(results) == pytest.approx(0.4375)


def test_mrr_of_one_question_is_its_reciprocal_rank() -> None:
    assert mean_reciprocal_rank([(["x", "y", "a"], ["a"])]) == pytest.approx(1 / 3)


def test_mrr_needs_at_least_one_question() -> None:
    with pytest.raises(ValueError):
        mean_reciprocal_rank([])


def test_mrr_does_not_skip_a_question_without_sources() -> None:
    with pytest.raises(ValueError):
        mean_reciprocal_rank([(["a"], ["a"]), (["a"], [])])
