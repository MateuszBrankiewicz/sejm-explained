"""MPs and clubs: downloading both lists, and --mps / --all on the command line.

Contract under test (sejm.ingest.mps, sejm.ingest.fetch):
- fetch_mps(client, term, today) -> MpsFetch(mps, clubs, snapshot_saved, failed), frozen dataclass: requests
  term{term}/MP and term{term}/clubs, always fresh, saved as MP.json and clubs.json; mps and clubs are the
  numbers of entries (MPs with an expired mandate count too)
    - every MP needs an integer id > 0, a boolean active and a non-empty club; anything else, an empty list
      or a non-list is an ApiError, and MP.json, clubs.json and all versions stay as they were (also their
      modification time: it dates the snapshot when the cache is loaded)
    - every club needs a non-empty id and name; a bad answer or a failed request puts "term{term}/clubs" in
      `failed` with clubs == 0: the cached clubs stay, and the MP list with its version is still saved
    - both lists are versioned (tests/ingest/test_versions.py); snapshot_saved: a new MP version was written
- python -m sejm.ingest.fetch --mps downloads only these two; exclusive with the other options; output line
  "MPs: 499"; failed paths are printed and give exit code 1; make fetch-mps runs it
- --all downloads them too, before the sittings; a failure is recorded and the rest is still downloaded
"""

import gzip
import json
import re
from datetime import date
from pathlib import Path

import pytest

from sejm.ingest import fetch
from sejm.ingest.client import ApiError
from sejm.ingest.mps import MpsFetch, fetch_mps
from sejm.jsontypes import JSON

from .test_fetch import PROCEEDINGS, TODAY, FakeApi, make_client
from .test_fetch_term import CLUBS, MPS, PRINTS, two_sittings
from .test_prints import run_main

DAY_1 = date(2026, 12, 19)
DAY_2 = date(2026, 12, 20)


def mp(id_: JSON, club: JSON = "KO", *, active: JSON = True) -> dict[str, JSON]:
    return {
        "id": id_,
        "firstName": "Jan",
        "lastName": f"Nazwisko{id_}",
        "firstLastName": f"Jan Nazwisko{id_}",
        "active": active,
        "club": club,
    }


def without(entry: dict[str, JSON], key: str) -> JSON:
    return {k: v for k, v in entry.items() if k != key}


def club(id_: JSON, name: JSON) -> dict[str, JSON]:
    return {"id": id_, "name": name, "membersCount": 2, "email": "klub@sejm.pl"}


def three_mps() -> list[JSON]:
    return [mp(1), mp(2, "PiS"), mp(3, "PiS", active=False)]


def two_clubs() -> list[JSON]:
    return [club("KO", "Klub Koalicja Obywatelska"), club("PiS", "Klub Prawo i Sprawiedliwość")]


def answers(mps: JSON | int, clubs: JSON | int) -> dict[str, JSON | int]:
    return {MPS: mps, CLUBS: clubs}


def cached(raw_dir: Path, path: str) -> JSON:
    data: JSON = json.loads((raw_dir / f"{path}.json").read_text("utf-8"))
    return data


def saved_versions(raw_dir: Path, name: str, term: int = 10) -> dict[str, JSON]:
    """{"2026-12-19": answer} for every file of versions/{name}."""
    return {
        p.name.removesuffix(".json.gz"): json.loads(gzip.decompress(p.read_bytes()))
        for p in sorted((raw_dir / f"term{term}/versions/{name}").glob("*"))
    }


def tree(raw_dir: Path) -> dict[str, tuple[int, bytes]]:
    """Modification time and content of every file."""
    return {
        p.relative_to(raw_dir).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
        for p in raw_dir.rglob("*")
        if p.is_file()
    }


# 3.5 and not 3: FakeApi takes an int for an HTTP status.
NOT_A_LIST: dict[str, JSON | int] = {
    "HTTP 404": 404,
    "HTTP 503": 503,
    "empty list": [],
    "object": {"error": "overloaded"},
    "number": 3.5,
    "empty answer": None,  # httpx sends no body for json=None
    "HTML page": "<html>Proxy Error</html>",
}
BAD_MPS: dict[str, JSON | int] = {
    **NOT_A_LIST,
    "entry is not an object": [mp(1), "x"],
    "no id": [mp(1), without(mp(2), "id")],
    "id is a text": [mp(1), mp("2")],
    "id is zero": [mp(1), mp(0)],
    "id is negative": [mp(1), mp(-2)],
    "id is a boolean": [mp(1), mp(True)],
    "no active": [mp(1), without(mp(2), "active")],
    "active is a text": [mp(1), mp(2, active="true")],
    "active is a number": [mp(1), mp(2, active=1)],
    "no club": [mp(1), without(mp(2), "club")],
    "club is empty": [mp(1), mp(2, "")],
    "club is null": [mp(1), mp(2, None)],
    "inactive MP without a club": [mp(1), mp(2, "", active=False)],
}
BAD_CLUBS: dict[str, JSON | int] = {
    **NOT_A_LIST,
    "entry is not an object": [club("KO", "Klub"), "x"],
    "no id": [club("KO", "Klub"), without(club("PiS", "Klub"), "id")],
    "id is empty": [club("KO", "Klub"), club("", "Klub")],
    "id is a number": [club("KO", "Klub"), club(5, "Klub")],
    "no name": [club("KO", "Klub"), without(club("PiS", "Klub"), "name")],
    "name is empty": [club("KO", "Klub"), club("PiS", "")],
    "name is null": [club("KO", "Klub"), club("PiS", None)],
}


# --- fetch_mps ---


def test_both_lists_land_in_the_cache_with_a_version_each(tmp_path: Path) -> None:
    api = FakeApi(answers(three_mps(), two_clubs()))

    result = fetch_mps(make_client(tmp_path, api), 10, DAY_1)

    assert result == MpsFetch(mps=3, clubs=2, snapshot_saved=True, failed=[])
    assert sorted(api.requested) == [MPS, CLUBS]
    assert cached(tmp_path, MPS) == three_mps()
    assert cached(tmp_path, CLUBS) == two_clubs()
    assert saved_versions(tmp_path, "MP") == {"2026-12-19": three_mps()}
    assert saved_versions(tmp_path, "clubs") == {"2026-12-19": two_clubs()}


def test_another_term_uses_its_own_paths(tmp_path: Path) -> None:
    api = FakeApi({"term9/MP": three_mps(), "term9/clubs": two_clubs()})

    fetch_mps(make_client(tmp_path, api), 9, DAY_1)

    assert (tmp_path / "term9/MP.json").is_file()
    assert (tmp_path / "term9/clubs.json").is_file()
    assert saved_versions(tmp_path, "MP", 9) == {"2026-12-19": three_mps()}
    assert not (tmp_path / "term10").exists()


def test_equal_answer_is_asked_for_again_but_gives_no_version(tmp_path: Path) -> None:
    fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), two_clubs()))), 10, DAY_1)
    api = FakeApi(answers(three_mps(), two_clubs()))

    result = fetch_mps(make_client(tmp_path, api), 10, DAY_2)

    assert result == MpsFetch(mps=3, clubs=2, snapshot_saved=False, failed=[])
    assert sorted(api.requested) == [MPS, CLUBS]
    assert list(saved_versions(tmp_path, "MP")) == ["2026-12-19"]
    assert list(saved_versions(tmp_path, "clubs")) == ["2026-12-19"]


def test_changed_mp_list_is_saved_as_a_new_version(tmp_path: Path) -> None:
    # the club is the same: any change of the list is a version
    newer: list[JSON] = [mp(1), mp(2, "PiS") | {"email": "nowy@sejm.pl"}, mp(3, "PiS", active=False), mp(4)]
    fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), two_clubs()))), 10, DAY_1)

    result = fetch_mps(make_client(tmp_path, FakeApi(answers(newer, two_clubs()))), 10, DAY_2)

    assert result == MpsFetch(mps=4, clubs=2, snapshot_saved=True, failed=[])
    assert cached(tmp_path, MPS) == newer
    assert saved_versions(tmp_path, "MP") == {"2026-12-19": three_mps(), "2026-12-20": newer}
    assert list(saved_versions(tmp_path, "clubs")) == ["2026-12-19"]


def test_new_clubs_version_alone_is_not_a_saved_snapshot(tmp_path: Path) -> None:
    newer: list[JSON] = [*two_clubs(), club("Lewica", "Klub Lewica")]
    fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), two_clubs()))), 10, DAY_1)

    result = fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), newer))), 10, DAY_2)

    assert result == MpsFetch(mps=3, clubs=3, snapshot_saved=False, failed=[])
    assert cached(tmp_path, CLUBS) == newer
    assert saved_versions(tmp_path, "clubs") == {"2026-12-19": two_clubs(), "2026-12-20": newer}


@pytest.mark.parametrize("bad", BAD_MPS.values(), ids=BAD_MPS.keys())
def test_bad_mp_list_is_an_error_and_leaves_the_whole_cache_as_it_was(
    tmp_path: Path, bad: JSON | int
) -> None:
    fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), two_clubs()))), 10, DAY_1)
    before = tree(tmp_path)
    newer_clubs: list[JSON] = [*two_clubs(), club("Lewica", "Klub Lewica")]

    with pytest.raises(ApiError):
        fetch_mps(make_client(tmp_path, FakeApi(answers(bad, newer_clubs))), 10, DAY_2)

    assert tree(tmp_path) == before


@pytest.mark.parametrize("bad", BAD_MPS.values(), ids=BAD_MPS.keys())
def test_bad_mp_list_without_a_cached_copy_saves_nothing(tmp_path: Path, bad: JSON | int) -> None:
    with pytest.raises(ApiError):
        fetch_mps(make_client(tmp_path, FakeApi(answers(bad, two_clubs()))), 10, DAY_1)

    assert tree(tmp_path) == {}


@pytest.mark.parametrize("bad", BAD_CLUBS.values(), ids=BAD_CLUBS.keys())
def test_bad_clubs_do_not_lose_the_mp_list(tmp_path: Path, bad: JSON | int) -> None:
    fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), two_clubs()))), 10, DAY_1)
    before = tree(tmp_path)
    newer: list[JSON] = [*three_mps(), mp(4)]

    result = fetch_mps(make_client(tmp_path, FakeApi(answers(newer, bad))), 10, DAY_2)

    assert result == MpsFetch(mps=4, clubs=0, snapshot_saved=True, failed=[CLUBS])
    assert cached(tmp_path, MPS) == newer
    assert saved_versions(tmp_path, "MP") == {"2026-12-19": three_mps(), "2026-12-20": newer}
    after = tree(tmp_path)
    assert {p: f for p, f in after.items() if "clubs" in p} == {
        p: f for p, f in before.items() if "clubs" in p
    }


@pytest.mark.parametrize("bad", BAD_CLUBS.values(), ids=BAD_CLUBS.keys())
def test_bad_clubs_without_a_cached_copy_are_not_saved(tmp_path: Path, bad: JSON | int) -> None:
    result = fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), bad))), 10, DAY_1)

    assert result == MpsFetch(mps=3, clubs=0, snapshot_saved=True, failed=[CLUBS])
    assert sorted(tree(tmp_path)) == ["term10/MP.json", "term10/versions/MP/2026-12-19.json.gz"]


@pytest.mark.parametrize("name", ["MP", "clubs"])
def test_interrupted_run_does_not_lose_the_date_of_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # The version comes first: MP.json alone would get its version, with a later date, in the next run.
    new_mps: list[JSON] = [*three_mps(), mp(4)]
    new_clubs: list[JSON] = [*two_clubs(), club("Lewica", "Klub Lewica")]
    fetch_mps(make_client(tmp_path, FakeApi(answers(three_mps(), two_clubs()))), 10, DAY_1)

    def interrupted(target: Path, _content: str | bytes) -> None:
        if target.name == f"{name}.json":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr("sejm.ingest.client.write_atomic", interrupted)
        fetch_mps(make_client(tmp_path, FakeApi(answers(new_mps, new_clubs))), 10, DAY_2)

    fetch_mps(make_client(tmp_path, FakeApi(answers(new_mps, new_clubs))), 10, date(2026, 12, 24))
    assert list(saved_versions(tmp_path, name)) == ["2026-12-19", "2026-12-20"]


# --- command line ---


@pytest.mark.parametrize("other", ["69", "--all", "--prints", "--interpellations"])
def test_mps_option_excludes_the_others(other: str) -> None:
    with pytest.raises(SystemExit) as e:
        fetch.main(["--mps", other])
    assert e.value.code == 2


def test_mps_option_downloads_only_the_mps_and_clubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, api = run_main(
        tmp_path, monkeypatch, {**two_sittings(), **answers(three_mps(), two_clubs())}, ["--mps"]
    )

    assert code == 0
    assert sorted(api.requested) == [MPS, CLUBS]
    assert re.search(r"^MPs: 3\b", capsys.readouterr().out, re.M)
    assert list(saved_versions(tmp_path, "MP")) == [TODAY.isoformat()]


@pytest.mark.parametrize("answer", [503, []])
def test_mps_option_fails_with_exit_code_1_when_the_mps_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: JSON | int
) -> None:
    code, _ = run_main(tmp_path, monkeypatch, answers(answer, two_clubs()), ["--mps"])

    assert code == 1
    assert f"failed: {MPS}\n" in capsys.readouterr().out


@pytest.mark.parametrize("answer", [503, []])
def test_mps_option_fails_with_exit_code_1_when_only_the_clubs_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: JSON | int
) -> None:
    code, _ = run_main(tmp_path, monkeypatch, answers(three_mps(), answer), ["--mps"])

    out = capsys.readouterr().out
    assert code == 1
    assert re.search(r"^MPs: 3\b", out, re.M)
    assert f"failed: {CLUBS}\n" in out
    assert cached(tmp_path, MPS) == three_mps()


def test_all_downloads_the_mps_and_clubs_before_the_sittings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, api = run_main(tmp_path, monkeypatch, two_sittings(), ["--all"])

    out = capsys.readouterr().out
    assert code == 0
    assert max(api.requested.index(MPS), api.requested.index(CLUBS)) < api.requested.index(PROCEEDINGS)
    assert out.index("MPs: 2") < out.index("sitting 2:")
    assert (tmp_path / f"{MPS}.json").is_file()
    assert (tmp_path / f"{CLUBS}.json").is_file()


@pytest.mark.parametrize("broken", [MPS, CLUBS])
def test_all_goes_on_when_the_mps_or_clubs_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], broken: str
) -> None:
    code, api = run_main(tmp_path, monkeypatch, {**two_sittings(), broken: 503}, ["--all"])

    out = capsys.readouterr().out
    assert code == 1
    assert f"failed: {broken}\n" in out
    assert PRINTS in api.requested
    assert "sitting 2:" in out
    assert "sitting 1:" in out
    assert (tmp_path / "term10/votings/1/1.json").is_file()


def test_all_downloads_the_mps_also_when_the_prints_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _ = run_main(tmp_path, monkeypatch, {**two_sittings(), PRINTS: 503}, ["--all"])

    assert code == 1
    assert (tmp_path / f"{MPS}.json").is_file()


@pytest.mark.parametrize("argv", [["2"], ["--prints"]])
def test_other_downloads_leave_the_mps_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    code, api = run_main(tmp_path, monkeypatch, two_sittings(), argv)

    assert code == 0
    assert not {MPS, CLUBS} & set(api.requested)


def test_make_target_runs_the_option() -> None:
    makefile = (Path(__file__).parent.parent.parent / "Makefile").read_text(encoding="utf-8")

    assert re.search(r"^fetch-mps:.*\n\t.*python -m sejm\.ingest\.fetch --mps\s*$", makefile, re.M)
