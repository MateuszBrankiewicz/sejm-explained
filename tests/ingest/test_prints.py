"""Prints: downloading the list of every print of the term, and --prints / --all on the command line.

Contract under test (sejm.ingest.prints, sejm.ingest.fetch):
- fetch_prints(client, term, today=None) -> int: one request, term{term}/prints with refresh=True (prints
  are added all the time), saved as <raw_dir>/term{term}/prints.json; returns the number of top-level prints
  (additionalPrints are inside them and are not counted)
    - an empty list or a non-list never replaces a good cached copy; the cached copy is returned and
      counted instead
    - with no cached copy to fall back on, an empty or non-list answer is an ApiError and nothing is saved
    - ApiError from the client propagates
    - a changed list is also kept as versions/prints/{today}.json.gz (tests/ingest/test_versions.py); None
      means date.today(). A rejected answer gives no version, also when the cached copy is returned instead
- python -m sejm.ingest.fetch --prints downloads only the prints; exclusive with SITTING and --all
- --all downloads the prints first; an ApiError there is printed and recorded as the failed path
  "term{term}/prints", and the sittings are still downloaded
- output line "prints: 3790"; exit code 1 if anything failed, else 0; a single SITTING does not fetch prints
"""

import gzip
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


# --- versions ---


def saved_versions(tmp_path: Path) -> dict[str, JSON]:
    """{"2026-12-19": answer} for every file of versions/prints."""
    return {
        p.name.removesuffix(".json.gz"): json.loads(gzip.decompress(p.read_bytes()))
        for p in sorted((tmp_path / "term10/versions/prints").glob("*"))
    }


def test_only_a_changed_list_gives_a_new_version(tmp_path: Path) -> None:
    newer = [*term_prints(), print_entry("3400", "Nowy druk")]
    for day, answer in ((19, term_prints()), (20, term_prints()), (21, newer)):
        fetch_prints(make_client(tmp_path, FakeApi({PRINTS: answer})), 10, date(2026, 12, day))

    assert saved_versions(tmp_path) == {"2026-12-19": term_prints(), "2026-12-21": newer}


def test_version_without_a_given_date_is_dated_today(tmp_path: Path) -> None:
    before = date.today()
    fetch_prints(make_client(tmp_path, FakeApi({PRINTS: term_prints()})), 10)
    after = date.today()  # another day only when midnight passes during the test

    [day] = saved_versions(tmp_path)
    assert day in {before.isoformat(), after.isoformat()}


@pytest.mark.parametrize("bad", [[], {"error": "overloaded"}, 3.5, True])
def test_bad_answer_gives_no_version(tmp_path: Path, bad: JSON) -> None:
    # A copy from before versions were kept: it was not downloaded today, so it must not get today's date.
    (tmp_path / "term10").mkdir()
    (tmp_path / f"{PRINTS}.json").write_text(json.dumps(term_prints()), encoding="utf-8")

    assert fetch_prints(make_client(tmp_path, FakeApi({PRINTS: bad})), 10, TODAY) == 2

    assert saved_versions(tmp_path) == {}


def test_interrupted_run_does_not_lose_the_date_of_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(_target: Path, _content: str | bytes) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr("sejm.ingest.client.write_atomic", interrupted)
        fetch_prints(make_client(tmp_path, FakeApi({PRINTS: term_prints()})), 10, date(2026, 12, 19))

    fetch_prints(make_client(tmp_path, FakeApi({PRINTS: term_prints()})), 10, date(2026, 12, 21))
    assert list(saved_versions(tmp_path)) == ["2026-12-19"]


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
    assert len(saved_versions(tmp_path)) == 1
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
