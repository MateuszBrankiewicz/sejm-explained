"""Prints ("druki") of a term into the raw cache.

The contract is defined by tests/ingest/test_prints.py.
"""

from sejm.ingest.client import ApiError, SejmClient
from sejm.jsontypes import JSON


def _is_nonempty_list(data: JSON) -> bool:
    return isinstance(data, list) and bool(data)


def fetch_prints(client: SejmClient, term: int) -> int:
    """Download term{term}/prints (always fresh) and return the number of top-level prints."""
    path = f"term{term}/prints"
    data = client.get_json(path, refresh=True, keep=_is_nonempty_list)
    if not isinstance(data, list) or not data:
        raise ApiError(f"{path}: expected a non-empty list, got {type(data).__name__}")
    return len(data)
