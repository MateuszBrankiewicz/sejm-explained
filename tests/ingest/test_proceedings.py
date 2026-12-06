"""Which sitting days to download: past days only, future and today are left for the next run.

Contract under test (sejm.ingest.proceedings):
- SittingDay(term, proceeding, day, refresh=False)
  with .transcripts_path -> "term10/proceedings/69/2026-11-18/transcripts"
- days_to_fetch(term, proceedings_json, today, refresh_days=7) -> list[SittingDay], sorted by day
- days from the last refresh_days days get refresh=True: the transcript list can be published
  late or grow after the first download, so the cached copy is not trusted yet
- a malformed date is skipped with a warning (logged), like other malformed entries: one bad
  value in the API must not stop the whole download
- transcripts_published(data) -> bool: the keep= rule for .../transcripts answers. The API returns
  {"statements": [...]} also for days without a transcript yet (spike: sitting 72, 0 statements);
  such an answer is not saved, so any later run asks again, even after the refresh window
"""

import logging
from datetime import date
from typing import Any

import pytest

from sejm.ingest.proceedings import SittingDay, days_to_fetch, transcripts_published

TODAY = date(2026, 12, 6)


def proc(number: int, *dates: str) -> dict[str, Any]:
    return {"number": number, "title": f"{number}. Posiedzenie Sejmu RP", "dates": list(dates)}


def test_past_days_are_fetched() -> None:
    days = days_to_fetch(10, [proc(69, "2026-11-18", "2026-11-19")], TODAY)

    assert days == [
        SittingDay(term=10, proceeding=69, day=date(2026, 11, 18), refresh=False),
        SittingDay(term=10, proceeding=69, day=date(2026, 11, 19), refresh=False),
    ]


def test_future_sitting_is_skipped() -> None:
    # Spike: sitting 72 planned for 2026-12-17 already exists in the API, with 0 statements.
    days = days_to_fetch(10, [proc(71, "2026-12-02"), proc(72, "2026-12-17", "2026-12-18")], TODAY)

    assert [d.proceeding for d in days] == [71]


def test_today_is_skipped_because_the_transcript_is_not_complete() -> None:
    days = days_to_fetch(10, [proc(71, "2026-12-05", "2026-12-06", "2026-12-07")], TODAY)

    assert [d.day for d in days] == [date(2026, 12, 5)]


def test_future_day_comes_back_in_a_later_run() -> None:
    proceedings = [proc(72, "2026-12-17")]

    assert days_to_fetch(10, proceedings, TODAY) == []
    assert days_to_fetch(10, proceedings, date(2026, 12, 18)) == [
        SittingDay(term=10, proceeding=72, day=date(2026, 12, 17), refresh=True)
    ]


def test_entries_without_number_or_dates_are_ignored() -> None:
    # The spike filtered out number 0 and empty dates; the list really contains such entries.
    days = days_to_fetch(10, [proc(0, "2026-11-01"), proc(70), proc(69, "2026-11-18")], TODAY)

    assert [d.proceeding for d in days] == [69]


def test_entries_missing_the_keys_are_ignored() -> None:
    entries: list[dict[str, Any]] = [
        {"number": 70, "title": "bez dat"},
        {"dates": ["2026-11-01"], "title": "bez numeru"},
        proc(69, "2026-11-18"),
    ]

    assert [d.proceeding for d in days_to_fetch(10, entries, TODAY)] == [69]


def test_malformed_date_is_skipped_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="sejm.ingest.proceedings"):
        days = days_to_fetch(10, [proc(69, "2026-11-18", "18.11.2026", None)], TODAY)  # pyright: ignore[reportArgumentType]

    assert [d.day for d in days] == [date(2026, 11, 18)]
    assert "18.11.2026" in caplog.text
    assert "69" in caplog.text


def test_recent_days_are_marked_for_refresh() -> None:
    # TODAY = 2026-12-06, refresh_days=7: from 2026-11-29 (inclusive) the list is fetched again.
    days = days_to_fetch(10, [proc(70, "2026-11-28", "2026-11-29"), proc(71, "2026-12-05")], TODAY)

    assert [(d.day, d.refresh) for d in days] == [
        (date(2026, 11, 28), False),
        (date(2026, 11, 29), True),
        (date(2026, 12, 5), True),
    ]


def test_refresh_window_is_configurable() -> None:
    days = days_to_fetch(10, [proc(71, "2026-12-05")], TODAY, refresh_days=0)

    assert [d.refresh for d in days] == [False]


def test_result_is_sorted_by_day_even_if_the_api_list_is_not() -> None:
    days = days_to_fetch(10, [proc(70, "2026-11-25"), proc(69, "2026-11-18")], TODAY)

    assert [d.day for d in days] == [date(2026, 11, 18), date(2026, 11, 25)]


def test_transcripts_path_matches_the_cache_layout() -> None:
    d = SittingDay(term=10, proceeding=69, day=date(2026, 11, 18))

    assert d.transcripts_path == "term10/proceedings/69/2026-11-18/transcripts"


# --- keep rule for the transcript list ---


def test_transcript_with_statements_is_published() -> None:
    assert transcripts_published({"statements": [{"num": 0, "name": "Marszałek"}]})


def test_empty_statements_is_not_published() -> None:
    assert not transcripts_published({"statements": []})


def test_missing_statements_or_other_shape_is_not_published() -> None:
    assert not transcripts_published({})
    assert not transcripts_published([])
    assert not transcripts_published(None)
