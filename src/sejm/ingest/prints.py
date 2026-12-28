"""Prints ("druki") of a term into the raw cache.

The contract is defined by tests/ingest/test_prints.py.
"""

from datetime import date

from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.versions import save_version
from sejm.jsontypes import JSON


def _is_nonempty_list(data: JSON) -> bool:
    return isinstance(data, list) and bool(data)


def fetch_prints(client: SejmClient, term: int, today: date | None = None) -> int:
    """Download term{term}/prints (always fresh), version changes, and return the top-level count."""
    path = f"term{term}/prints"

    def keep(data: JSON) -> bool:
        if not _is_nonempty_list(data):
            return False
        # Before the list itself: after an interruption in between, the change would get a later date.
        save_version(client.raw_dir, term, "prints", data, today or date.today())
        return True

    data = client.get_json(path, refresh=True, keep=keep)
    if not isinstance(data, list) or not data:
        raise ApiError(f"{path}: expected a non-empty list, got {type(data).__name__}")
    return len(data)
