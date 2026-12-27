"""Votings: downloading one sitting's votings, and print numbers from a voting's title.

Contract under test (sejm.ingest.votings):
- fetch_votings(client, term, sitting) -> VotingsFetch(sitting, votings, failed)
    1. term{term}/votings/{sitting} with refresh=True (votings are added while a sitting goes on)
    2. term{term}/votings/{sitting}/{n} for every votingNumber in the list, cached: a voting that is
       already downloaded is not asked for again
    - ApiError on the list propagates; ApiError on one voting is recorded in failed and the rest goes on
    - an entry without an int votingNumber > 0 is skipped with a warning
- print_numbers(text) -> list[str]: print numbers named in a voting's title, topic or description,
  in order, without duplicates. The API has no field for them. Forms seen on sitting 69:
  "(druki nr 3138, 3329 i 3329-A)", "(druk nr 123)", "z druku nr 3295", "z druku 3295",
  "dotyczące druku 3295 (...)"; "wniosek z druku" without a number gives nothing
"""

import logging
from pathlib import Path

import pytest

from sejm.ingest.client import ApiError
from sejm.ingest.votings import VotingsFetch, fetch_votings, print_numbers
from sejm.jsontypes import JSON

from .test_fetch import FakeApi, make_client

LIST = "term10/votings/69"


def voting(n: int) -> JSON:
    return {"votingNumber": n, "title": f"Głosowanie {n}", "votes": [{"MP": 1, "club": "KO", "vote": "YES"}]}


def sitting_69(*nums: int) -> dict[str, JSON | int]:
    answers: dict[str, JSON | int] = {LIST: [{"votingNumber": n, "title": f"Głosowanie {n}"} for n in nums]}
    answers.update({f"{LIST}/{n}": voting(n) for n in nums})
    return answers


# --- fetch_votings ---


def test_list_and_every_voting_land_in_the_cache(tmp_path: Path) -> None:
    result = fetch_votings(make_client(tmp_path, FakeApi(sitting_69(1, 2, 3))), 10, 69)

    assert result == VotingsFetch(sitting=69, votings=3, failed=[])
    assert (tmp_path / f"{LIST}.json").is_file()
    assert sorted(p.name for p in (tmp_path / LIST).glob("*.json")) == ["1.json", "2.json", "3.json"]


def test_second_run_only_asks_for_the_list(tmp_path: Path) -> None:
    fetch_votings(make_client(tmp_path, FakeApi(sitting_69(1, 2))), 10, 69)
    api = FakeApi(sitting_69(1, 2, 3))  # one voting added since

    result = fetch_votings(make_client(tmp_path, api), 10, 69)

    assert api.requested == [LIST, f"{LIST}/3"]
    assert result.votings == 3


def test_one_failing_voting_does_not_stop_the_sitting(tmp_path: Path) -> None:
    answers = sitting_69(1, 2, 3)
    answers[f"{LIST}/2"] = 500

    result = fetch_votings(make_client(tmp_path, FakeApi(answers)), 10, 69)

    assert result.failed == [f"{LIST}/2"]
    assert result.votings == 2


def test_failing_list_propagates(tmp_path: Path) -> None:
    with pytest.raises(ApiError):
        fetch_votings(make_client(tmp_path, FakeApi({LIST: 503})), 10, 69)


@pytest.mark.parametrize("bad", [{"title": "bez numeru"}, {"votingNumber": "2"}, {"votingNumber": 0}, None])
def test_malformed_list_entry_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: JSON
) -> None:
    answers = sitting_69(1)
    listing = answers[LIST]
    assert isinstance(listing, list)
    listing.append(bad)

    with caplog.at_level(logging.WARNING, logger="sejm.ingest.votings"):
        result = fetch_votings(make_client(tmp_path, FakeApi(answers)), 10, 69)

    assert result.votings == 1
    assert "69" in caplog.text


# --- print_numbers ---


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("Pkt. 8 Sprawozdanie Komisji o projekcie ustawy (druki nr 2884 i 3130)", ["2884", "3130"]),
        ("Pkt. 1 Sprawozdanie Komisji (druki nr 2621, 3326 i 3326-A)", ["2621", "3326", "3326-A"]),
        ("Pkt. 3 Informacja Prezesa Rady Ministrów (druk nr 3301)", ["3301"]),
        ("Pkt. 4 Sprawozdanie (druk nr 3301) - kontynuacja", ["3301"]),
        ("głosowanie nad przyjęciem wniosku w sprawie sprawozdania z druku nr 3205.", ["3205"]),
        ("głosowanie nad przyjęciem wniosku z druku 3205.", ["3205"]),
        ("Głosowanie proceduralne dotyczące druku 3295 (zwiększenie zdolności produkcji)", ["3295"]),
        ("Głosowanie dotyczące sprawozdania z druku 3112 (świadczenia opieki zdrowotnej)", ["3112"]),
        ("wniosek z druku", []),
        ("Wniosek o przerwę", []),
        ("", []),
        ("(druki nr 3138 i 3329) ... z druku nr 3138.", ["3138", "3329"]),  # no duplicates
    ],
)
def test_print_numbers(text: str, numbers: list[str]) -> None:
    assert print_numbers(text) == numbers


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("Druk nr 930 - wniosek o skrócenie terminu, o którym mowa w art. 44 ust. 3", ["930"]),  # voting 25/4
        ("Głosowanie proceduralne w sprawie druków nr 2730 i 2764", ["2730", "2764"]),
        ("Głosowanie proceduralne dotyczące druków 2227 i 2228", ["2227", "2228"]),
    ],
)
def test_print_numbers_in_other_forms_of_the_word(text: str, numbers: list[str]) -> None:
    assert print_numbers(text) == numbers


def test_print_numbers_does_not_take_other_numbers_near_a_print() -> None:
    # "Pkt. 8" and the year are not prints; neither is an article number after the print
    text = "Pkt. 8 Sprawozdanie z 2026 r. (druki nr 2884 i 3130), art. 44 ust. 3 regulaminu"

    assert print_numbers(text) == ["2884", "3130"]
