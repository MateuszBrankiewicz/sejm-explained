"""Search quality metrics: recall@k and MRR. Pure functions, no database.

The contract is defined by tests/search/test_metrics.py.
"""

from collections.abc import Iterable, Iterator
from itertools import islice


def recall_at_k(found: Iterable[str], expected: Iterable[str], k: int) -> float:
    """Share of expected sources appearing among the first k distinct found sources."""
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
    expected_set = set(expected)
    if not expected_set:
        raise ValueError("expected sources must not be empty")
    hits = sum(1 for source in islice(_unique(found), k) if source in expected_set)
    return hits / len(expected_set)


def reciprocal_rank(found: Iterable[str], expected: Iterable[str]) -> float:
    """1 / rank of the first expected source among distinct found sources, or 0.0 on a miss."""
    expected_set = set(expected)
    if not expected_set:
        raise ValueError("expected sources must not be empty")
    for rank, source in enumerate(_unique(found), start=1):
        if source in expected_set:
            return 1.0 / rank
    return 0.0


def mean_reciprocal_rank(results: Iterable[tuple[Iterable[str], Iterable[str]]]) -> float:
    """Mean reciprocal rank across (found, expected) question pairs."""
    ranks = [reciprocal_rank(found, expected) for found, expected in results]
    if not ranks:
        raise ValueError("results must not be empty")
    return sum(ranks) / len(ranks)


def _unique(sources: Iterable[str]) -> Iterator[str]:
    """Yield each source id once, at its first position (multiple chunks of one source count once)."""
    seen: set[str] = set()
    for source in sources:
        if source not in seen:
            seen.add(source)
            yield source
