"""Prints: downloading the list of every print of the term, and --prints / --all on the command line.

Contract under test (sejm.ingest.prints, sejm.ingest.fetch):
- fetch_prints(client, term) -> int: one request, term{term}/prints with refresh=True (prints are added
  all the time), saved as <raw_dir>/term{term}/prints.json; returns the number of top-level prints
  (additionalPrints are inside them and are not counted)
    - an empty list or a non-list never replaces a good cached copy; the cached copy is returned and
      counted instead
    - with no cached copy to fall back on, an empty or non-list answer is an ApiError and nothing is saved
    - ApiError from the client propagates
- python -m sejm.ingest.fetch --prints downloads only the prints; exclusive with SITTING and --all
- --all downloads the prints first; an ApiError there is printed and recorded as the failed path
  "term{term}/prints", and the sittings are still downloaded
- output line "prints: 3790"; exit code 1 if anything failed, else 0; a single SITTING does not fetch prints
"""

import json
from datetime import date
from pathlib import Path

import pytest

from sejm.ingest import fetch
from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.prints import fetch_prints
from sejm.jsontypes import JSON

from .test_fetch import PROCEEDINGS, TODAY, FakeApi, make_client
from .test_fetch_term import PRINTS, two_sittings


def print_entry(number: str, title: str, **fields: JSON) -> JSON:
    return {
        "number": number,
        "title": title,
        "documentDate": "2026-09-25",
        "deliveryDate": "2026-09-28",
        "changeDate": "2026-10-01T12:52:02",
        "processPrint": [],
        "attachments": [f"{number}.pdf"],
        "term": 10,
        **fields,
    }


def term_prints() -> list[JSON]:
    """Two top-level prints; the first carries an additional print, which is not counted."""
    return [
        print_entry(
            "3138",
            "Rządowy projekt ustawy",
            additionalPrints=[print_entry("3138-001", "Opinia", numberAssociated=["3138"])],
        ),
        print_entry("3329", "Poselski projekt ustawy"),
    ]


def cached(tmp_path: Path) -> JSON:
    data: JSON = json.loads((tmp_path / f"{PRINTS}.json").read_text("utf-8"))
    return data


# --- fetch_prints ---


def test_prints_land_in_the_cache_and_top_level_ones_are_counted(tmp_path: Path) -> None:
    api = FakeApi({PRINTS: term_prints()})

    assert fetch_prints(make_client(tmp_path, api), 10) == 2

    assert api.requested == [PRINTS]
    assert cached(tmp_path) == term_prints()  # additionalPrints kept inside


def test_prints_of_another_term_use_that_terms_path(tmp_path: Path) -> None:
    api = FakeApi({"term9/prints": term_prints()})

    assert fetch_prints(make_client(tmp_path, api), 9) == 2

    assert (tmp_path / "term9/prints.json").is_file()
    assert not (tmp_path / "term10").exists()


def test_every_run_asks_for_the_list_again(tmp_path: Path) -> None:
    fetch_prints(make_client(tmp_path, FakeApi({PRINTS: term_prints()})), 10)
    newer = [*term_prints(), print_entry("3400", "Nowy druk")]
    api = FakeApi({PRINTS: newer})

    assert fetch_prints(make_client(tmp_path, api), 10) == 3

    assert api.requested == [PRINTS]
    assert cached(tmp_path) == newer


@pytest.mark.parametrize("bad", [[], {"error": "overloaded"}, 3.5, True])
def test_bad_answer_does_not_replace_a_good_cached_copy(tmp_path: Path, bad: JSON) -> None:
    fetch_prints(make_client(tmp_path, FakeApi({PRINTS: term_prints()})), 10)

    assert fetch_prints(make_client(tmp_path, FakeApi({PRINTS: bad})), 10) == 2

    assert cached(tmp_path) == term_prints()


@pytest.mark.parametrize("bad", [[], {"error": "overloaded"}, 3.5, True])
def test_bad_answer_without_a_cached_copy_is_an_error_and_is_not_saved(tmp_path: Path, bad: JSON) -> None:
    with pytest.raises(ApiError):
        fetch_prints(make_client(tmp_path, FakeApi({PRINTS: bad})), 10)

    assert not (tmp_path / f"{PRINTS}.json").exists()


@pytest.mark.parametrize("status", [404, 503])
def test_failing_request_propagates_and_keeps_the_cached_copy(tmp_path: Path, status: int) -> None:
    fetch_prints(make_client(tmp_path, FakeApi({PRINTS: term_prints()})), 10)

    with pytest.raises(ApiError):
        fetch_prints(make_client(tmp_path, FakeApi({PRINTS: status})), 10)

    assert cached(tmp_path) == term_prints()


# --- command line ---


def run_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: dict[str, JSON | int], argv: list[str]
) -> tuple[int, FakeApi]:
    api = FakeApi(answers)
    client = make_client(tmp_path, api)

    def from_settings(_: object) -> SejmClient:
        return client

    monkeypatch.setattr(SejmClient, "from_settings", from_settings)

    class FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return TODAY

    monkeypatch.setattr(fetch, "date", FixedDate)
    return fetch.main(argv), api


@pytest.mark.parametrize("argv", [["--prints", "--all"], ["69", "--prints"]])
def test_prints_option_excludes_sitting_and_all(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as e:
        fetch.main(argv)
    assert e.value.code == 2


def test_prints_option_downloads_only_the_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, api = run_main(tmp_path, monkeypatch, two_sittings(), ["--prints"])

    assert code == 0
    assert api.requested == [PRINTS]
    assert (tmp_path / f"{PRINTS}.json").is_file()
    assert "prints: 2" in capsys.readouterr().out


@pytest.mark.parametrize("answer", [503, []])
def test_prints_option_fails_with_exit_code_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: JSON | int
) -> None:
    answers = two_sittings()
    answers[PRINTS] = answer

    code, _ = run_main(tmp_path, monkeypatch, answers, ["--prints"])

    assert code == 1
    assert PRINTS in "".join(capsys.readouterr())


def test_all_downloads_the_prints_before_the_sittings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, api = run_main(tmp_path, monkeypatch, two_sittings(), ["--all"])

    out = capsys.readouterr().out
    assert code == 0
    assert api.requested[0] == PRINTS
    assert api.requested.index(PRINTS) < api.requested.index(PROCEEDINGS)
    assert out.index("prints: 2") < out.index("sitting 2:")
    assert (tmp_path / f"{PRINTS}.json").is_file()


def test_all_goes_on_with_the_sittings_when_the_prints_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = two_sittings()
    answers[PRINTS] = 503

    code, _ = run_main(tmp_path, monkeypatch, answers, ["--all"])

    out = capsys.readouterr().out
    assert code == 1
    assert f"failed: {PRINTS}" in out
    assert "sitting 2:" in out
    assert "sitting 1:" in out
    assert (tmp_path / "term10/votings/1/1.json").is_file()


def test_single_sitting_does_not_fetch_the_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, api = run_main(tmp_path, monkeypatch, two_sittings(), ["2"])

    assert code == 0
    assert PRINTS not in api.requested
    assert "prints:" not in capsys.readouterr().out
