"""Votings of one sitting into the raw cache, and print numbers named in a voting's title.

The contract is defined by tests/ingest/test_votings.py.
"""

import logging
import re
from dataclasses import dataclass

from sejm.ingest.client import ApiError, SejmClient

log = logging.getLogger(__name__)

# Same number format as in agenda titles: "3138", "3326-A", "123¹".
_NUMBER = r"\d+[⁰¹²³⁴⁵⁶⁷⁸⁹]*(?:-[A-Za-z0-9]+)?"
# "druki nr 1, 2 i 3", "Druk nr 1", "druku nr 1", "druku 1", "druków 1 i 2"; the list ends at anything else.
_PRINT_REF = re.compile(rf"\b[Dd]ruk(?:i|u|ów)?\s+(?:nr\s+)?({_NUMBER}(?:(?:\s*,\s*|\s+i\s+){_NUMBER})*)")
_PRINT_NUMBER = re.compile(_NUMBER)


@dataclass(frozen=True)
class VotingsFetch:
    sitting: int
    votings: int  # votings now in the cache (downloaded or already there)
    failed: list[str]  # API paths that ended in ApiError


def fetch_votings(client: SejmClient, term: int, sitting: int) -> VotingsFetch:
    """Download the votings list of a sitting (always fresh) and every voting not cached yet."""
    path = f"term{term}/votings/{sitting}"
    listing = client.get_json(path, refresh=True)
    entries = listing if isinstance(listing, list) else []
    votings, failed = 0, list[str]()
    for entry in entries:
        number = entry.get("votingNumber") if isinstance(entry, dict) else None
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            log.warning("sitting %d: skipping malformed voting entry %r", sitting, entry)
            continue
        try:
            client.get_json(f"{path}/{number}")
        except ApiError as e:
            log.warning("%s", e)
            failed.append(f"{path}/{number}")
            continue
        votings += 1
    return VotingsFetch(sitting=sitting, votings=votings, failed=failed)


def print_numbers(text: str) -> list[str]:
    """Print numbers named in the text, in order, without duplicates."""
    found: list[str] = []
    for ref in _PRINT_REF.finditer(text):
        for number in _PRINT_NUMBER.findall(ref[1]):
            if number not in found:
                found.append(number)
    return found
