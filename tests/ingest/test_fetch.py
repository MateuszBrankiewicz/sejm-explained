"""Downloading one whole sitting into the raw cache. No real network: httpx.MockTransport.

Contract under test (sejm.ingest.fetch):
- fetch_sitting(client, term, proceeding, today) -> SittingFetch
- SittingFetch(proceeding, days, not_published, statements, failed), frozen dataclass:
    days: list[date]           days whose transcript list was published, in order
    not_published: list[date]  past days whose list came back empty ({"statements": []})
    statements: int            statement HTML files now in the cache (downloaded or already there)
    failed: list[str]          API paths that ended in ApiError (list or single statement)
- steps:
    1. term{term}/proceedings with refresh=True (new sittings and days appear over time);
       a proceeding number not in that list -> ValueError (typo in `make fetch SITTING=...`)
    2. days from days_to_fetch(): today and future days are not requested at all
    3. per day: .../transcripts with refresh=day.refresh and keep=transcripts_published
    4. per statement in the list (num 0, the day overview, included): .../transcripts/{num} as HTML,
       never refreshed: a statement already in the cache is not downloaded again
- ApiError on the proceedings list propagates (nothing can be done without it); ApiError on one
  day list or one statement is recorded in failed and the rest of the sitting is still downloaded,
  so a rerun only asks for what is missing
- a list entry without an int num >= 0 is skipped with a warning, like malformed dates
- assumption: statement HTML does not change after publication (if corrections show up in the
  data report, statements get the same refresh window as the lists)
"""

import logging
from datetime import date
from pathlib import Path

import httpx
import pytest

from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.fetch import SittingFetch, fetch_sitting
from sejm.jsontypes import JSON

BASE = "https://api.test/sejm"
TODAY = date(2026, 12, 19)
PROCEEDINGS = "term10/proceedings"


def day_path(proceeding: int, day: str) -> str:
    return f"{PROCEEDINGS}/{proceeding}/{day}/transcripts"


def statement_list(*nums: JSON) -> JSON:
    return {"statements": [{"num": n, "name": f"Mówca {n}", "memberID": 0} for n in nums]}


class FakeApi:
    """API answering from a {path: answer} dict; records every requested path.

    An answer is JSON data, an HTML string, or an int HTTP status. Missing paths answer 404.
    """

    def __init__(self, answers: dict[str, JSON | int]) -> None:
        self.answers = answers
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/sejm/")
        self.requested.append(path)
        answer = self.answers.get(path, 404)
        if isinstance(answer, int) and not isinstance(answer, bool):
            return httpx.Response(answer)
        if isinstance(answer, str):
            return httpx.Response(200, text=answer, headers={"content-type": "text/html; charset=utf-8"})
        return httpx.Response(200, json=answer)


def make_client(tmp_path: Path, api: FakeApi) -> SejmClient:
    return SejmClient(
        BASE,
        tmp_path,
        transport=httpx.MockTransport(api),
        retries=0,
        min_interval_s=0.0,
        sleep=lambda _: None,
        clock=lambda: 0.0,
    )


def sitting_69() -> dict[str, JSON | int]:
    """Sitting 69: two past days, 3 + 2 statements. Sitting 70 exists too and must not be touched."""
    return {
        PROCEEDINGS: [
            {"number": 69, "dates": ["2026-11-18", "2026-11-19"]},
            {"number": 70, "dates": ["2026-11-25"]},
        ],
        day_path(69, "2026-11-18"): statement_list(0, 1, 2),
        **{f"{day_path(69, '2026-11-18')}/{n}": f"<p>18 listopada, {n}</p>" for n in (0, 1, 2)},
        day_path(69, "2026-11-19"): statement_list(0, 1),
        **{f"{day_path(69, '2026-11-19')}/{n}": f"<p>19 listopada, {n}</p>" for n in (0, 1)},
    }


# --- happy path ---


def test_whole_sitting_lands_in_the_raw_cache(tmp_path: Path) -> None:
    fetch_sitting(make_client(tmp_path, FakeApi(sitting_69())), 10, 69, TODAY)

    day = tmp_path / day_path(69, "2026-11-18")
    assert (day.parent / "transcripts.json").is_file()
    assert (day / "2.html").read_text(encoding="utf-8") == "<p>18 listopada, 2</p>"
    assert sorted(p.name for p in day.glob("*.html")) == ["0.html", "1.html", "2.html"]
    next_day = tmp_path / day_path(69, "2026-11-19")
    assert sorted(p.name for p in next_day.glob("*.html")) == ["0.html", "1.html"]


def test_summary_counts_days_and_statements(tmp_path: Path) -> None:
    result = fetch_sitting(make_client(tmp_path, FakeApi(sitting_69())), 10, 69, TODAY)

    assert result == SittingFetch(
        proceeding=69,
        days=[date(2026, 11, 18), date(2026, 11, 19)],
        not_published=[],
        statements=5,
        failed=[],
    )


def test_other_sittings_are_not_requested(tmp_path: Path) -> None:
    api = FakeApi(sitting_69())
    fetch_sitting(make_client(tmp_path, api), 10, 69, TODAY)

    assert not [p for p in api.requested if "/70/" in p]


def test_unknown_sitting_is_an_error(tmp_path: Path) -> None:
    api = FakeApi(sitting_69())

    with pytest.raises(ValueError, match="96"):
        fetch_sitting(make_client(tmp_path, api), 10, 96, TODAY)
    assert api.requested == [PROCEEDINGS]


# --- days that are not there yet ---


def test_future_and_today_are_not_requested(tmp_path: Path) -> None:
    answers = sitting_69()
    answers[PROCEEDINGS] = [{"number": 69, "dates": ["2026-11-18", "2026-12-19", "2026-12-20"]}]
    api = FakeApi(answers)

    result = fetch_sitting(make_client(tmp_path, api), 10, 69, TODAY)

    assert result.days == [date(2026, 11, 18)]
    assert not [p for p in api.requested if "2026-12-19" in p or "2026-12-20" in p]


def test_day_without_transcript_is_reported_and_not_saved(tmp_path: Path) -> None:
    # Spike: the API answers {"statements": []} for days whose transcript is not out yet.
    answers = sitting_69()
    answers[day_path(69, "2026-11-19")] = statement_list()

    result = fetch_sitting(make_client(tmp_path, FakeApi(answers)), 10, 69, TODAY)

    assert result.days == [date(2026, 11, 18)]
    assert result.not_published == [date(2026, 11, 19)]
    assert result.statements == 3
    assert not (tmp_path / f"{day_path(69, '2026-11-19')}.json").exists()


# --- reruns ---


def test_second_run_only_asks_for_the_proceedings_list(tmp_path: Path) -> None:
    fetch_sitting(make_client(tmp_path, FakeApi(sitting_69())), 10, 69, TODAY)
    api = FakeApi(sitting_69())

    result = fetch_sitting(make_client(tmp_path, api), 10, 69, TODAY)

    assert api.requested == [PROCEEDINGS]
    assert result.statements == 5


def test_recent_day_list_is_refreshed_and_only_new_statements_are_downloaded(tmp_path: Path) -> None:
    today = date(2026, 11, 20)  # both days are inside the 7-day refresh window
    fetch_sitting(make_client(tmp_path, FakeApi(sitting_69())), 10, 69, today)

    answers = sitting_69()
    answers[day_path(69, "2026-11-19")] = statement_list(0, 1, 2)  # one statement published late
    answers[f"{day_path(69, '2026-11-19')}/2"] = "<p>19 listopada, 2</p>"
    api = FakeApi(answers)

    result = fetch_sitting(make_client(tmp_path, api), 10, 69, today)

    assert [p for p in api.requested if "/transcripts/" in p] == [f"{day_path(69, '2026-11-19')}/2"]
    assert day_path(69, "2026-11-18") in api.requested
    assert result.statements == 6


def test_day_already_downloaded_survives_an_empty_answer_on_refresh(tmp_path: Path) -> None:
    today = date(2026, 11, 20)
    fetch_sitting(make_client(tmp_path, FakeApi(sitting_69())), 10, 69, today)

    answers = sitting_69()
    answers[day_path(69, "2026-11-19")] = statement_list()  # API briefly answers empty

    result = fetch_sitting(make_client(tmp_path, FakeApi(answers)), 10, 69, today)

    assert result.days == [date(2026, 11, 18), date(2026, 11, 19)]
    assert result.not_published == []
    assert result.statements == 5


# --- failures ---


def test_one_failing_statement_does_not_stop_the_sitting(tmp_path: Path) -> None:
    answers = sitting_69()
    broken = f"{day_path(69, '2026-11-18')}/1"
    answers[broken] = 500

    result = fetch_sitting(make_client(tmp_path, FakeApi(answers)), 10, 69, TODAY)

    assert result.failed == [broken]
    assert result.statements == 4
    assert (tmp_path / day_path(69, "2026-11-19") / "1.html").is_file()


def test_rerun_after_a_failure_asks_only_for_what_is_missing(tmp_path: Path) -> None:
    answers = sitting_69()
    broken = f"{day_path(69, '2026-11-18')}/1"
    answers[broken] = 500
    fetch_sitting(make_client(tmp_path, FakeApi(answers)), 10, 69, TODAY)
    api = FakeApi(sitting_69())  # the API works again

    result = fetch_sitting(make_client(tmp_path, api), 10, 69, TODAY)

    assert api.requested == [PROCEEDINGS, broken]
    assert result.failed == []
    assert result.statements == 5


def test_failing_day_list_is_recorded_and_other_days_continue(tmp_path: Path) -> None:
    answers = sitting_69()
    answers[day_path(69, "2026-11-18")] = 503

    result = fetch_sitting(make_client(tmp_path, FakeApi(answers)), 10, 69, TODAY)

    assert result.failed == [day_path(69, "2026-11-18")]
    assert result.days == [date(2026, 11, 19)]
    assert result.not_published == []
    assert result.statements == 2


def test_failing_proceedings_list_propagates(tmp_path: Path) -> None:
    answers = sitting_69()
    answers[PROCEEDINGS] = 503

    with pytest.raises(ApiError):
        fetch_sitting(make_client(tmp_path, FakeApi(answers)), 10, 69, TODAY)


# --- malformed lists ---


@pytest.mark.parametrize("bad", [{"name": "bez numeru"}, {"num": "3"}, {"num": -1}, {"num": True}, "3", None])
def test_malformed_statement_entry_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: JSON
) -> None:
    answers = sitting_69()
    good = statement_list(0, 1)
    assert isinstance(good, dict) and isinstance(good["statements"], list)
    good["statements"].append(bad)
    answers[day_path(69, "2026-11-19")] = good
    api = FakeApi(answers)

    with caplog.at_level(logging.WARNING, logger="sejm.ingest.fetch"):
        result = fetch_sitting(make_client(tmp_path, api), 10, 69, TODAY)

    assert result.statements == 5
    assert result.failed == []
    assert "2026-11-19" in caplog.text
