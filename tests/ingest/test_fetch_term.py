"""Downloading the whole term into the raw cache. No real network: httpx.MockTransport.

Contract under test (sejm.ingest.fetch):
- fetch_term(client, term, today) -> Iterator[tuple[SittingFetch, VotingsFetch]], one pair per
  sitting as soon as it is done (the whole term takes many hours, so progress must be visible)
- term{term}/proceedings is requested once, with refresh=True; ApiError on it propagates
- only sittings with at least one past day; planned ones (future dates, number 0) are not requested
- newest sitting first: an interrupted run leaves the most useful part of the term
- transcripts follow the rules of fetch_sitting, votings those of fetch_votings
- ApiError on one sitting's votings list is recorded in VotingsFetch.failed and the term goes on
- main(): SITTING or --all, exactly one of them; exit code 1 when anything failed
- main --all also downloads the prints first (tests/ingest/test_prints.py), then the MPs and clubs
  (tests/ingest/test_mps.py); a failure there is a failed path like any other
"""

from datetime import date
from pathlib import Path

import pytest

from sejm.ingest import fetch
from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.fetch import fetch_term
from sejm.jsontypes import JSON

from .test_fetch import PROCEEDINGS, TODAY, FakeApi, day_path, make_client, statement_list

PRINTS = "term10/prints"
MPS = "term10/MP"
CLUBS = "term10/clubs"


def two_sittings() -> dict[str, JSON | int]:
    """Sittings 1 and 2 are past; 3 is in the future and 0 is the API's number for planned ones."""
    answers: dict[str, JSON | int] = {
        PRINTS: [
            {"number": "3138", "title": "Projekt ustawy"},
            {"number": "3329", "title": "Projekt ustawy 2"},
        ],
        MPS: [
            {"id": 1, "firstLastName": "Jan Kowalski", "active": True, "club": "KO"},
            {"id": 2, "firstLastName": "Anna Nowak", "active": False, "club": "PiS"},
        ],
        CLUBS: [{"id": "KO", "name": "Koalicja Obywatelska"}],
        PROCEEDINGS: [
            {"number": 1, "dates": ["2026-11-04"]},
            {"number": 2, "dates": ["2026-11-18"]},
            {"number": 3, "dates": ["2027-01-13"]},
            {"number": 0, "dates": ["2027-06-02"]},
        ],
    }
    for sitting, day in ((1, "2026-11-04"), (2, "2026-11-18")):
        path = day_path(sitting, day)
        answers[path] = statement_list(0, 1)
        answers[f"{path}/0"] = "<p>przebieg</p>"
        answers[f"{path}/1"] = "<p>wypowiedź</p>"
        answers[f"term10/votings/{sitting}"] = [{"votingNumber": 1}]
        answers[f"term10/votings/{sitting}/1"] = {"votingNumber": 1, "votes": []}
    return answers


def test_past_sittings_newest_first_with_votings(tmp_path: Path) -> None:
    results = list(fetch_term(make_client(tmp_path, FakeApi(two_sittings())), 10, TODAY))

    assert [(s.proceeding, s.statements, v.sitting, v.votings) for s, v in results] == [
        (2, 2, 2, 1),
        (1, 2, 1, 1),
    ]
    assert all(not s.failed and not v.failed for s, v in results)
    assert (tmp_path / day_path(1, "2026-11-04") / "1.html").is_file()
    assert (tmp_path / "term10/votings/1/1.json").is_file()


def test_planned_sittings_are_not_requested_and_the_list_is_asked_for_once(tmp_path: Path) -> None:
    api = FakeApi(two_sittings())
    list(fetch_term(make_client(tmp_path, api), 10, TODAY))

    assert api.requested.count(PROCEEDINGS) == 1
    assert not [p for p in api.requested if p.startswith(("term10/votings/3", "term10/votings/0"))]
    assert not [p for p in api.requested if "2027" in p]


def test_sittings_are_reported_one_by_one(tmp_path: Path) -> None:
    api = FakeApi(two_sittings())
    first, _ = next(iter(fetch_term(make_client(tmp_path, api), 10, TODAY)))

    assert first.proceeding == 2
    assert not [p for p in api.requested if "/1/" in p]


def test_second_run_only_asks_for_lists(tmp_path: Path) -> None:
    list(fetch_term(make_client(tmp_path, FakeApi(two_sittings())), 10, TODAY))
    api = FakeApi(two_sittings())
    list(fetch_term(make_client(tmp_path, api), 10, TODAY))

    assert api.requested == [PROCEEDINGS, "term10/votings/2", "term10/votings/1"]


def test_failures_are_recorded_and_the_term_goes_on(tmp_path: Path) -> None:
    answers = two_sittings()
    answers[day_path(2, "2026-11-18")] = 503
    answers["term10/votings/2"] = 503

    results = list(fetch_term(make_client(tmp_path, FakeApi(answers)), 10, TODAY))

    transcripts, votings = results[0]
    assert transcripts.failed == [day_path(2, "2026-11-18")]
    assert votings.failed == ["term10/votings/2"]
    assert (results[1][0].statements, results[1][1].votings) == (2, 1)


def test_failing_proceedings_list_propagates(tmp_path: Path) -> None:
    with pytest.raises(ApiError):
        list(fetch_term(make_client(tmp_path, FakeApi({PROCEEDINGS: 503})), 10, TODAY))


# --- command line ---


@pytest.mark.parametrize("argv", [[], ["69", "--all"]])
def test_sitting_or_all_but_not_both(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as e:
        fetch.main(argv)
    assert e.value.code == 2


@pytest.mark.parametrize(
    ("broken", "code"),
    [(None, 0), ("term10/votings/1/1", 1), (PROCEEDINGS, 1), (PRINTS, 1), (MPS, 1), (CLUBS, 1)],
)
def test_exit_code_of_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    broken: str | None,
    code: int,
) -> None:
    answers = two_sittings()
    if broken:
        answers[broken] = 503
    client = make_client(tmp_path, FakeApi(answers))

    def from_settings(_: object) -> SejmClient:
        return client

    monkeypatch.setattr(SejmClient, "from_settings", from_settings)

    class FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return TODAY

    monkeypatch.setattr(fetch, "date", FixedDate)

    assert fetch.main(["--all"]) == code
    if broken:
        assert broken in "".join(capsys.readouterr())
