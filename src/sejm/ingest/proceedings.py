"""Which sitting days to download, and when a transcript list counts as published.

The contract is defined by tests/ingest/test_proceedings.py.
"""

import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, cast

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SittingDay:
    term: int
    proceeding: int
    day: date
    refresh: bool = False

    @property
    def transcripts_path(self) -> str:
        return f"term{self.term}/proceedings/{self.proceeding}/{self.day.isoformat()}/transcripts"


def days_to_fetch(
    term: int, proceedings_json: Iterable[Any], today: date, refresh_days: int = 7
) -> list[SittingDay]:
    """Past sitting days (today and future excluded); the last refresh_days days get refresh=True."""
    refresh_from = today - timedelta(days=refresh_days)
    days = [
        SittingDay(term=term, proceeding=number, day=day, refresh=day >= refresh_from)
        for number, day in _sitting_dates(proceedings_json)
        if day < today
    ]
    return sorted(days, key=lambda d: (d.day, d.proceeding))


def _sitting_dates(proceedings_json: Iterable[Any]) -> Iterator[tuple[int, date]]:
    """(proceeding number, day) pairs; malformed entries and dates are skipped (bad dates with a warning)."""
    for entry in proceedings_json:
        if not isinstance(entry, dict):
            continue
        fields = cast(dict[str, Any], entry)
        number, dates = fields.get("number"), fields.get("dates")
        if not isinstance(number, int) or number <= 0 or not isinstance(dates, list):
            continue
        for raw in cast(list[Any], dates):
            try:
                day = date.fromisoformat(str(raw))
            except ValueError:
                log.warning("proceeding %d: skipping malformed date %r", number, raw)
                continue
            yield number, day


def transcripts_published(data: Any) -> bool:
    """keep= rule for .../transcripts: the API answers {"statements": []} for days not published yet."""
    if not isinstance(data, dict):
        return False
    statements = cast(dict[str, Any], data).get("statements")
    return isinstance(statements, list) and len(cast(list[Any], statements)) > 0
