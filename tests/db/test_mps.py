"""MPs, club names and dated MP lists into the database. Throw-away databases.

Contract under test (sejm.db.load):
- load_mps(conn, term, mps_json) -> MpLoad(total, added, updated): total = valid entries of the answer;
  added = new rows; updated = existing rows whose values changed. Unchanged rows are not written. An MP
  missing from the list stays as it was, is counted nowhere and gives a warning with its id. Malformed
  entries are skipped with a warning; other terms are never touched
- load_clubs(conn, term, clubs_json) -> int: sets club names from term{term}/clubs and returns the number of
  valid clubs in the answer; writes only differences; never deletes a club and never clears a name
- load_cache(conn, raw_dir, term):
    - CacheLoad.mps is the MpLoad; clubs.json gives the names, a missing one is a warning and the rest is
      loaded
    - the club history (tests/db/test_memberships.py) also uses every versions/MP/{date}.json.gz; MP.json is
      one more snapshot, dated by its modification time; only active MPs count; a badly named or unreadable
      version is skipped with a warning
    - a second load of the same cache writes no row of mp, club and mp_club_membership
    - loading after every download gives the same periods as one load of the final cache
- main(): the summary line starts with "N MPs (a added, u updated)"
"""

import gzip
import json
import logging
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest

from sejm.db.load import MpLoad, load_cache, load_clubs, load_mps, main
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.jsontypes import JSON

from .conftest import temp_database
from .test_votings import Conn, periods, rows, vote, voting, write_voting

pytestmark = pytest.mark.db

Rows = list[tuple[object, ...]]


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """Rolled back after each test; a transaction is already open, so nothing commits on its own."""
    with psycopg.connect(database_url) as conn:
        conn.execute("SELECT 1")
        yield conn
        conn.rollback()


def mp(id_: int, club: str = "KO", *, active: bool = True, **fields: JSON) -> dict[str, JSON]:
    return {
        "id": id_,
        "firstName": f"Imię{id_}",
        "lastName": f"Nazwisko{id_}",
        "firstLastName": f"Imię{id_} Nazwisko{id_}",
        "active": active,
        "districtNum": 13,
        "districtName": "Kraków",
        "club": club,
        **fields,
    }


def mp_rows(db: Conn, term: int = 10) -> Rows:
    return rows(
        db,
        "SELECT id, first_name, last_name, full_name, active, district_num, district_name"
        " FROM mp WHERE term = %s ORDER BY id",
        term,
    )


def club_names(db: Conn, term: int = 10) -> dict[object, object]:
    return {r[0]: r[1] for r in rows(db, "SELECT id, name FROM club WHERE term = %s", term)}


def versions(db: Conn, table: str, key: str = "id", term: int = 10) -> dict[object, tuple[object, ...]]:
    """Physical identity of each row: an unchanged row that was written again gets a new ctid / xmin."""
    query = f"SELECT {key}, xmin::text, ctid::text FROM {table} WHERE term = %s"
    return {r[0]: r[1:] for r in rows(db, query, term)}


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# --- load_mps ---


def test_new_mps_are_added(db: Conn) -> None:
    assert load_mps(db, 10, [mp(1), mp(2, active=False)]) == MpLoad(total=2, added=2, updated=0)

    assert mp_rows(db) == [
        (1, "Imię1", "Nazwisko1", "Imię1 Nazwisko1", True, 13, "Kraków"),
        (2, "Imię2", "Nazwisko2", "Imię2 Nazwisko2", False, 13, "Kraków"),
    ]


def test_second_load_of_mps_writes_nothing(db: Conn, caplog: pytest.LogCaptureFixture) -> None:
    listing: list[JSON] = [mp(1), mp(2), mp(3, districtNum=None, districtName=None)]
    load_mps(db, 10, listing)
    before = versions(db, "mp")

    with caplog.at_level(logging.WARNING):
        assert load_mps(db, 10, listing) == MpLoad(total=3, added=0, updated=0)

    assert versions(db, "mp") == before
    assert warnings_of(caplog) == []


@pytest.mark.parametrize(
    ("changed", "column"),
    [
        ({"firstName": "Anna"}, 1),
        ({"lastName": "Nowak"}, 2),
        ({"firstLastName": "Anna Nowak"}, 3),
        ({"active": False}, 4),
        ({"districtNum": 14}, 5),
        ({"districtNum": None}, 5),
        ({"districtName": "Tarnów"}, 6),
    ],
    ids=["firstName", "lastName", "firstLastName", "active", "districtNum", "no districtNum", "districtName"],
)
def test_changed_value_updates_only_that_mp(db: Conn, changed: dict[str, JSON], column: int) -> None:
    load_mps(db, 10, [mp(1), mp(2)])
    before_rows, before = mp_rows(db), versions(db, "mp")

    result = load_mps(db, 10, [mp(1), mp(2) | changed])

    assert result == MpLoad(total=2, added=0, updated=1)
    after_rows, after = mp_rows(db), versions(db, "mp")
    assert after_rows[0] == before_rows[0]
    assert [i for i in range(7) if after_rows[1][i] != before_rows[1][i]] == [column]
    assert after_rows[1][column] == next(iter(changed.values()))
    assert after[1] == before[1]


def test_new_and_changed_mps_are_counted_apart(db: Conn) -> None:
    load_mps(db, 10, [mp(1), mp(2), mp(3)])

    result = load_mps(db, 10, [mp(1), mp(2, active=False), mp(3), mp(4), mp(5)])

    assert result == MpLoad(total=5, added=2, updated=1)


def test_value_that_is_not_stored_is_not_an_update(db: Conn) -> None:
    load_mps(db, 10, [mp(1, numberOfVotes=100)])
    before = versions(db, "mp")

    assert load_mps(db, 10, [mp(1, "PiS", numberOfVotes=250)]) == MpLoad(total=1, added=0, updated=0)
    assert versions(db, "mp") == before


def test_mp_missing_from_the_list_stays_with_a_warning(db: Conn, caplog: pytest.LogCaptureFixture) -> None:
    load_mps(db, 10, [mp(1), mp(4711)])
    before_rows, before = mp_rows(db), versions(db, "mp")

    with caplog.at_level(logging.WARNING):
        assert load_mps(db, 10, [mp(1)]) == MpLoad(total=1, added=0, updated=0)

    assert mp_rows(db) == before_rows
    assert versions(db, "mp") == before
    assert any("4711" in message for message in warnings_of(caplog))


def test_malformed_mps_are_not_counted(db: Conn, caplog: pytest.LogCaptureFixture) -> None:
    listing: list[JSON] = [mp(1), mp(0), mp(2, firstName=None), mp(3) | {"active": "yes"}, "x"]

    with caplog.at_level(logging.WARNING):
        assert load_mps(db, 10, listing) == MpLoad(total=1, added=1, updated=0)

    assert [r[0] for r in mp_rows(db)] == [1]
    assert len(warnings_of(caplog)) >= 3


def test_mps_of_other_terms_are_never_touched(db: Conn, caplog: pytest.LogCaptureFixture) -> None:
    load_mps(db, 9, [mp(1, firstName="Dawny"), mp(4711)])
    before_rows, before = mp_rows(db, 9), versions(db, "mp", term=9)

    with caplog.at_level(logging.WARNING):
        assert load_mps(db, 10, [mp(1)]) == MpLoad(total=1, added=1, updated=0)

    assert mp_rows(db, 9) == before_rows
    assert versions(db, "mp", term=9) == before
    assert warnings_of(caplog) == []  # nobody is missing from term 10


# --- load_clubs ---


def test_club_names_are_set_for_new_clubs_and_those_known_from_votes(db: Conn) -> None:
    db.execute("INSERT INTO club (term, id) VALUES (10, 'KO'), (10, 'Kukiz15'), (9, 'KO')")

    result = load_clubs(
        db,
        10,
        [{"id": "KO", "name": "Koalicja Obywatelska"}, {"id": "niez.", "name": "Posłowie niezrzeszeni"}],
    )

    assert result == 2
    assert club_names(db) == {
        "KO": "Koalicja Obywatelska",
        "niez.": "Posłowie niezrzeszeni",
        "Kukiz15": None,  # a former club, not in the answer
    }
    assert club_names(db, 9) == {"KO": None}


def test_only_a_changed_club_name_is_written(db: Conn) -> None:
    clubs: list[JSON] = [{"id": "KO", "name": "Koalicja Obywatelska"}, {"id": "PiS", "name": "Prawo"}]
    load_clubs(db, 10, clubs)
    before = versions(db, "club")

    assert load_clubs(db, 10, clubs) == 2
    assert versions(db, "club") == before

    assert load_clubs(db, 10, [clubs[0], {"id": "PiS", "name": "Prawo i Sprawiedliwość"}]) == 2
    assert club_names(db) == {"KO": "Koalicja Obywatelska", "PiS": "Prawo i Sprawiedliwość"}
    assert versions(db, "club")["KO"] == before["KO"]


@pytest.mark.parametrize(
    "clubs",
    [
        [],
        {"error": "overloaded"},
        [{"id": "PiS", "name": "Prawo i Sprawiedliwość"}],
        [{"id": "KO", "name": None}],
        [{"id": "KO", "name": ""}],
        [{"id": "KO"}],
    ],
    ids=["empty list", "not a list", "club not in the answer", "name is null", "name is empty", "no name"],
)
def test_club_and_its_name_are_never_lost(db: Conn, clubs: JSON) -> None:
    load_clubs(db, 10, [{"id": "KO", "name": "Koalicja Obywatelska"}])
    before = versions(db, "club")

    load_clubs(db, 10, clubs)

    assert club_names(db)["KO"] == "Koalicja Obywatelska"
    assert versions(db, "club")["KO"] == before["KO"]


def test_malformed_clubs_are_skipped_and_not_counted(db: Conn) -> None:
    clubs: list[JSON] = [
        {"id": "KO", "name": "Koalicja Obywatelska"},
        {"id": "X", "name": ""},
        {"id": "Y"},
        {"id": "", "name": "Bez skrótu"},
        {"id": 5, "name": "Liczba"},
        "x",
    ]

    assert load_clubs(db, 10, clubs) == 1
    assert club_names(db) == {"KO": "Koalicja Obywatelska"}


# --- load_cache ---


def write_mps(raw_dir: Path, day: str, mps: list[JSON], *, version: bool) -> None:
    """MP.json as downloaded on the given day, with or without a new version of the list."""
    term_dir = raw_dir / "term10"
    term_dir.mkdir(parents=True, exist_ok=True)
    (term_dir / "proceedings.json").write_text(json.dumps([{"number": 69, "title": "69."}]), encoding="utf-8")
    path = term_dir / "MP.json"
    path.write_text(json.dumps(mps), encoding="utf-8")
    noon = datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=UTC).timestamp() + 12 * 3600
    os.utime(path, (noon, noon))
    if version:
        write_version(raw_dir, day, json.dumps(mps).encode())


def write_version(raw_dir: Path, day: str, content: bytes) -> None:
    directory = raw_dir / "term10/versions/MP"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{day}.json.gz").write_bytes(gzip.compress(content))


def write_clubs(raw_dir: Path, *ids: str) -> None:
    clubs = [{"id": id_, "name": f"Klub {id_}"} for id_ in ids]
    (raw_dir / "term10/clubs.json").write_text(json.dumps(clubs), encoding="utf-8")


def write_votes(raw_dir: Path, number: int, day: str, clubs: dict[int, str]) -> None:
    write_voting(raw_dir, voting(number, f"{day}T10:00:00", [vote(i, c) for i, c in clubs.items()]))


def test_change_keeps_the_date_of_the_version_that_first_showed_it(db: Conn, tmp_path: Path) -> None:
    changed = [("A", None, date(2026, 3, 10), "votes"), ("B", date(2026, 3, 10), None, "snapshot")]
    write_votes(tmp_path, 1, "2026-03-01", {1: "A"})
    write_mps(tmp_path, "2026-03-10", [mp(1, "B")], version=True)
    load_cache(db, tmp_path, 10)
    assert periods(db, 1) == changed

    write_mps(tmp_path, "2026-03-20", [mp(1, "B")], version=False)  # downloaded again, no change
    load_cache(db, tmp_path, 10)
    assert periods(db, 1) == changed

    write_votes(tmp_path, 2, "2026-04-01", {1: "B"})  # the next vote confirms the change
    write_mps(tmp_path, "2026-04-10", [mp(1, "B")], version=False)
    load_cache(db, tmp_path, 10)
    assert periods(db, 1) == changed


def test_mp_list_without_a_version_counts_on_the_day_of_the_file(db: Conn, tmp_path: Path) -> None:
    write_votes(tmp_path, 1, "2026-03-01", {1: "A"})
    write_mps(tmp_path, "2026-03-10", [mp(1, "B")], version=True)
    write_mps(tmp_path, "2026-04-01", [mp(1, "C")], version=False)

    load_cache(db, tmp_path, 10)

    assert [p[:3] for p in periods(db, 1)] == [
        ("A", None, date(2026, 3, 10)),
        ("B", date(2026, 3, 10), date(2026, 4, 1)),
        ("C", date(2026, 4, 1), None),
    ]


def test_mp_who_becomes_inactive_gets_no_wrong_change(db: Conn, tmp_path: Path) -> None:
    # An expired mandate keeps a stale club in the MP list: it must not look like a change back.
    write_votes(tmp_path, 1, "2026-03-01", {1: "A", 2: "A"})
    write_mps(tmp_path, "2026-03-10", [mp(1, "B"), mp(2, "A")], version=True)
    write_mps(tmp_path, "2026-04-01", [mp(1, "A", active=False), mp(2, "B", active=False)], version=True)
    write_mps(tmp_path, "2026-05-01", [mp(1, "A", active=False), mp(2, "B", active=False)], version=False)

    load_cache(db, tmp_path, 10)

    assert periods(db, 1) == [
        ("A", None, date(2026, 3, 10), "votes"),
        ("B", date(2026, 3, 10), None, "snapshot"),
    ]
    assert periods(db, 2) == [("A", None, None, "votes")]


def test_bad_versions_are_skipped_with_a_warning(
    db: Conn, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_votes(tmp_path, 1, "2026-03-01", {1: "A"})
    write_mps(tmp_path, "2026-03-10", [mp(1, "B")], version=True)
    write_mps(tmp_path, "2026-04-01", [mp(1, "B")], version=False)
    write_version(tmp_path, "2026-03-05", b'[{"id": 1')
    write_version(tmp_path, "latest", json.dumps([mp(1, "C")]).encode())

    with caplog.at_level(logging.WARNING):
        load_cache(db, tmp_path, 10)

    assert periods(db, 1) == [
        ("A", None, date(2026, 3, 10), "votes"),
        ("B", date(2026, 3, 10), None, "snapshot"),
    ]
    assert any("2026-03-05" in message for message in warnings_of(caplog))
    assert any("latest" in message for message in warnings_of(caplog))


def test_load_cache_sets_club_names(db: Conn, tmp_path: Path) -> None:
    write_votes(tmp_path, 1, "2026-03-01", {1: "Kukiz15", 2: "A"})
    write_mps(tmp_path, "2026-03-10", [mp(1, "A"), mp(2, "A")], version=True)
    write_clubs(tmp_path, "A", "B")

    result = load_cache(db, tmp_path, 10)

    assert result.mps == MpLoad(total=2, added=2, updated=0)
    assert club_names(db) == {"A": "Klub A", "B": "Klub B", "Kukiz15": None}


def test_load_cache_without_clubs_json_loads_the_rest_with_a_warning(
    db: Conn, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_mps(tmp_path, "2026-03-10", [mp(1, "A")], version=True)
    write_clubs(tmp_path, "A")
    load_cache(db, tmp_path, 10)
    (tmp_path / "term10/clubs.json").unlink()
    caplog.clear()

    with caplog.at_level(logging.WARNING):
        result = load_cache(db, tmp_path, 10)

    assert (result.mps.total, result.sittings, result.memberships) == (1, 1, 1)
    assert any("clubs" in message for message in warnings_of(caplog))
    assert club_names(db) == {"A": "Klub A"}


def download_by_download(raw_dir: Path) -> Iterator[None]:
    """A cache that grows; yields after every state in which `make load` could run."""
    write_votes(raw_dir, 1, "2026-03-01", {1: "A", 2: "A", 3: "B"})
    write_mps(raw_dir, "2026-03-02", [mp(1, "A"), mp(2, "A"), mp(3, "B"), mp(4, "A")], version=True)
    write_clubs(raw_dir, "A", "B")
    yield
    write_mps(raw_dir, "2026-03-10", [mp(1, "B"), mp(2, "C"), mp(3, "B"), mp(4, "A")], version=True)
    yield
    write_mps(raw_dir, "2026-03-12", [mp(1, "B"), mp(2, "C"), mp(3, "B"), mp(4, "A")], version=False)
    write_clubs(raw_dir, "A", "B", "C")
    yield
    write_votes(raw_dir, 2, "2026-03-15", {1: "B", 2: "A", 3: "B"})  # confirms MP 1, contradicts MP 2
    yield
    write_mps(
        raw_dir,
        "2026-04-01",
        [mp(1, "C"), mp(2, "A"), mp(3, "B", active=False), mp(4, "B"), mp(5, "C")],
        version=True,
    )
    yield
    write_votes(raw_dir, 3, "2026-04-10", {1: "C", 2: "B", 4: "B", 5: "C"})
    write_mps(
        raw_dir,
        "2026-04-20",
        [mp(1, "A"), mp(2, "B"), mp(3, "B", active=False), mp(4, "B"), mp(5, "C")],
        version=True,
    )
    yield


def test_loading_after_every_download_gives_the_same_as_one_load_of_the_final_cache(
    db: Conn, tmp_path: Path
) -> None:
    for _ in download_by_download(tmp_path):
        load_cache(db, tmp_path, 10)
    step_by_step = {i: periods(db, i) for i in range(1, 6)}
    mps = mp_rows(db)
    db.rollback()
    db.execute("SELECT 1")
    assert mp_rows(db) == []

    load_cache(db, tmp_path, 10)

    assert {i: periods(db, i) for i in range(1, 6)} == step_by_step
    assert mp_rows(db) == mps
    march, april, last = date(2026, 3, 10), date(2026, 4, 1), date(2026, 4, 20)
    assert step_by_step == {
        1: [
            ("A", None, march, "votes"),
            ("B", march, april, "snapshot"),
            ("C", april, last, "snapshot"),
            ("A", last, None, "snapshot"),
        ],
        2: [("A", None, date(2026, 4, 10), "votes"), ("B", date(2026, 4, 10), None, "votes")],
        3: [("B", None, None, "votes")],
        4: [("B", None, None, "votes")],  # first vote on 2026-04-10: older snapshots add nothing
        5: [("C", None, None, "votes")],
    }


# --- main ---


@pytest.fixture
def cli(tmp_path: Path, empty_database_url: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A committed throw-away database and a raw dir, both given to main() through the environment."""
    apply_migrations(empty_database_url, MIGRATIONS_DIR)
    monkeypatch.setenv("SEJM_DATABASE_URL", empty_database_url)
    monkeypatch.setenv("SEJM_RAW_DIR", str(tmp_path))
    monkeypatch.setenv("SEJM_TERM", "10")
    return tmp_path, empty_database_url


def all_versions(url: str) -> list[dict[object, tuple[object, ...]]]:
    with psycopg.connect(url) as conn:
        return [
            versions(conn, "mp"),
            versions(conn, "club"),
            versions(conn, "mp_club_membership", "mp_id || club_id || during::text"),
        ]


def test_main_counts_new_and_changed_mps_and_writes_no_row_twice(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    for _ in download_by_download(raw_dir):
        pass

    assert main() == 0
    assert capsys.readouterr().out.startswith("5 MPs (5 added, 0 updated), 1 sittings, ")
    before = all_versions(url)
    assert [len(table) for table in before] == [5, 3, 9]

    assert main() == 0
    assert capsys.readouterr().out.startswith("5 MPs (0 added, 0 updated), 1 sittings, ")
    assert all_versions(url) == before

    mps: list[JSON] = [
        mp(1, "A"),
        mp(2, "B", active=False),
        mp(3, active=False),
        mp(4, "B"),
        mp(5, "C"),
        mp(6),
    ]
    write_mps(raw_dir, "2026-05-01", mps, version=True)
    assert main() == 0
    assert capsys.readouterr().out.startswith("6 MPs (1 added, 1 updated), 1 sittings, ")


def test_main_without_clubs_and_versions_still_succeeds(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_mps(raw_dir, "2026-03-10", [mp(1, "A")], version=False)

    assert main() == 0

    assert capsys.readouterr().out.startswith("1 MPs (1 added, 0 updated), ")
    with psycopg.connect(url) as conn:
        assert periods(conn, 1) == [("A", None, None, "snapshot")]
