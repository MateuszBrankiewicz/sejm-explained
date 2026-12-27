"""Prints into the database, from term{term}/prints.json. Throw-away database.

Contract under test (sejm.db.prints, sejm.db.load):
- load_prints(conn, term, prints_json) -> PrintLoad(prints, added, updated, duplicates, failed), one
  transaction; top-level prints and their additionalPrints are rows of their own
    - number: all whitespace removed (also in processPrint and numberAssociated); title: whitespace
      collapsed and stripped; "389 -001" is "389-001", "1041-004\\r\\n" is "1041-004"
    - process_prints from processPrint and associated_prints from numberAssociated, [] when missing
    - dates are as given (documentDate may be later than deliveryDate); changeDate has no zone and is
      Warsaw local time; a missing or malformed date is NULL with a warning, the print stays
    - an entry without a non-empty string number or title is skipped with a warning and recorded in
      `failed`; its valid additionalPrints are still loaded
    - the same number twice with the same content: one row, not reported
    - the same number twice with different content (an error in the source): the row is the one with an
      attachment whose file stem equals the number; if that does not decide, the one with the earliest
      changeDate. Every dropped one is logged and its cleaned number is added to `duplicates`. The
      result does not depend on the order in the list
    - prints = rows stored or already up to date; added = new rows; updated = existing rows whose
      values changed. A second load of the same data gives added=0, updated=0 and does not write
      unchanged rows. A row no longer in the list stays; other terms are never touched
- load_cache(...) -> CacheLoad(..., prints): loads term{term}/prints.json; a missing file is
  prints=None with a warning and the rest is loaded
- main(): the summary line has the number of prints ("N prints"); `failed` prints count as skipped
  (exit code 1); `duplicates` do not, they are permanent errors of the source
"""

import json
import logging
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest

from sejm.db.load import load_cache, main
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.db.prints import PrintLoad, load_prints
from sejm.jsontypes import JSON

from .conftest import temp_database

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
Row = tuple[object, ...]


def print_entry(number: str, title: str = "Tytuł druku", **fields: JSON) -> dict[str, JSON]:
    clean = re.sub(r"\s+", "", number)
    return {
        "number": number,
        "title": title,
        "documentDate": "2026-09-25",
        "deliveryDate": "2026-09-28",
        "changeDate": "2026-10-01T12:52:02",
        "processPrint": [],
        "attachments": [f"{clean}.pdf"],
        "term": 10,
        **fields,
    }


def three_prints() -> list[JSON]:
    """3138 with one additional print (an opinion on it), and 3329."""
    return [
        print_entry(
            "3138",
            "Rządowy projekt ustawy",
            processPrint=["3138"],
            additionalPrints=[
                print_entry(
                    "3138-001", "Opinia o projekcie", processPrint=["3138"], numberAssociated=["3138"]
                )
            ],
        ),
        print_entry("3329", "Poselski projekt ustawy", processPrint=["3329"]),
    ]


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """Rolled back after each test; a transaction is already open, so load_prints cannot commit on its own."""
    with psycopg.connect(database_url) as conn:
        conn.execute("SELECT 1")
        yield conn
        conn.rollback()


@pytest.fixture
def autocommit_db() -> Iterator[Conn]:
    """A database of its own, in autocommit mode: only a transaction opened by the code under test counts."""
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        with psycopg.connect(url, autocommit=True) as conn:
            yield conn


def table(db: Conn, term: int = 10) -> list[Row]:
    return db.execute(
        "SELECT number, title, document_date, delivery_date, change_date, process_prints, associated_prints"
        " FROM print WHERE term = %s ORDER BY number",
        (term,),
    ).fetchall()


def row(db: Conn, number: str, term: int = 10) -> Row:
    found = [r for r in table(db, term) if r[0] == number]
    assert len(found) == 1, f"print {number}: {found}"
    return found[0]


def numbers(db: Conn, term: int = 10) -> list[object]:
    return [r[0] for r in table(db, term)]


def versions(db: Conn, term: int = 10) -> dict[object, Row]:
    """Physical identity of each row: an unchanged row that was written again gets a new ctid / xmin."""
    rows = db.execute(
        "SELECT number, xmin::text, ctid::text FROM print WHERE term = %s ORDER BY number", (term,)
    ).fetchall()
    return {r[0]: r[1:] for r in rows}


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# --- one print becomes one row ---


def test_top_level_and_additional_prints_are_rows_of_their_own(db: Conn) -> None:
    result = load_prints(db, 10, three_prints())

    assert result == PrintLoad(prints=3, added=3, updated=0, duplicates=[], failed=[])
    assert numbers(db) == ["3138", "3138-001", "3329"]


def test_fields_are_stored(db: Conn) -> None:
    load_prints(db, 10, three_prints())

    assert row(db, "3138-001") == (
        "3138-001",
        "Opinia o projekcie",
        date(2026, 9, 25),
        date(2026, 9, 28),
        datetime(2026, 10, 1, 10, 52, 2, tzinfo=UTC),  # 12:52:02 in Warsaw in October (CEST, UTC+2)
        ["3138"],
        ["3138"],
    )
    assert row(db, "3138")[5:] == (["3138"], [])  # a top-level print has no numberAssociated


def test_change_date_is_warsaw_local_time_in_winter_too(db: Conn) -> None:
    load_prints(db, 10, [print_entry("3400", changeDate="2026-12-01T12:00:00")])

    assert row(db, "3400")[4] == datetime(2026, 12, 1, 11, 0, tzinfo=UTC)  # CET, UTC+1


def test_document_date_later_than_delivery_date_is_stored_as_given(db: Conn) -> None:
    load_prints(db, 10, [print_entry("3400", documentDate="2026-10-05", deliveryDate="2026-09-28")])

    assert row(db, "3400")[2:4] == (date(2026, 10, 5), date(2026, 9, 28))


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("389 -001", "389-001"),
        ("1307-A -002", "1307-A-002"),
        ("1041-004\r\n", "1041-004"),
        (" 672,672-A-001", "672,672-A-001"),
        ("B0023994DA81F131C1258CCF0060C286", "B0023994DA81F131C1258CCF0060C286"),
    ],
)
def test_number_loses_all_whitespace(db: Conn, raw: str, clean: str) -> None:
    result = load_prints(db, 10, [print_entry("389", additionalPrints=[print_entry(raw)])])

    assert numbers(db) == sorted(["389", clean])
    assert result.failed == []


def test_whitespace_is_removed_from_process_and_associated_numbers(db: Conn) -> None:
    entry = print_entry(
        "1307-A -002",
        processPrint=["1307-A ", " 1307 -B", "18127-z"],  # the last one is not a print: stored as given
        numberAssociated=["1307\r\n", "1307-A"],
    )

    load_prints(db, 10, [entry])

    assert row(db, "1307-A-002")[5:] == (["1307-A", "1307-B", "18127-z"], ["1307", "1307-A"])


def test_title_whitespace_is_collapsed_and_stripped(db: Conn) -> None:
    load_prints(db, 10, [print_entry("3400", "  Projekt\r\nustawy  o   zmianie\nustawy \r\n")])

    assert row(db, "3400")[1] == "Projekt ustawy o zmianie ustawy"


@pytest.mark.parametrize("empty", ["missing", "empty"])
def test_missing_process_and_associated_prints_are_empty_lists(db: Conn, empty: str) -> None:
    entry = print_entry("3400-001")
    del entry["processPrint"]
    if empty == "empty":
        entry["processPrint"] = []
        entry["numberAssociated"] = []

    load_prints(db, 10, [entry])

    assert row(db, "3400-001")[5:] == ([], [])


# --- malformed dates ---


@pytest.mark.parametrize(("field", "column"), [("documentDate", 2), ("deliveryDate", 3), ("changeDate", 4)])
@pytest.mark.parametrize("bad", ["missing", "not a date", "2026-13-45"])
def test_missing_or_malformed_date_is_null_with_a_warning_and_the_print_stays(
    db: Conn, caplog: pytest.LogCaptureFixture, field: str, column: int, bad: str
) -> None:
    entry = print_entry("3400")
    if bad == "missing":
        del entry[field]
    else:
        entry[field] = bad
    expected: list[object] = [
        "3400",
        "Tytuł druku",
        date(2026, 9, 25),
        date(2026, 9, 28),
        datetime(2026, 10, 1, 10, 52, 2, tzinfo=UTC),
        [],
        [],
    ]
    expected[column] = None

    with caplog.at_level(logging.WARNING):
        result = load_prints(db, 10, [entry])

    assert result == PrintLoad(prints=1, added=1, updated=0, duplicates=[], failed=[])
    assert list(row(db, "3400")) == expected
    assert any("3400" in message for message in warnings_of(caplog))


def test_change_date_out_of_range_in_utc_is_null_too(db: Conn, caplog: pytest.LogCaptureFixture) -> None:
    # year 1 (an empty .NET date) is valid in Warsaw time but does not exist in UTC
    with caplog.at_level(logging.WARNING):
        result = load_prints(db, 10, [print_entry("3400", changeDate="0001-01-01T00:00:00")])

    assert result == PrintLoad(prints=1, added=1, updated=0, duplicates=[], failed=[])
    assert row(db, "3400")[4] is None
    assert any("3400" in message for message in warnings_of(caplog))


# --- entries that cannot be loaded ---


@pytest.mark.parametrize("bad", [{"error": "overloaded"}, None, "prints"])
def test_answer_that_is_not_a_list_is_a_failure(
    db: Conn, caplog: pytest.LogCaptureFixture, bad: JSON
) -> None:
    with caplog.at_level(logging.WARNING):
        result = load_prints(db, 10, bad)

    assert (result.prints, len(result.failed)) == (0, 1)
    assert warnings_of(caplog)


BAD_ENTRIES: list[dict[str, JSON]] = [
    {"title": "Bez numeru"},
    {"number": "", "title": "Pusty numer"},
    {"number": " \r\n", "title": "Numer z samych spacji"},
    {"number": None, "title": "Numer null"},
    {"number": 3138, "title": "Numer jako liczba"},
    {"number": "3400"},
    {"number": "3400", "title": ""},
    {"number": "3400", "title": None},
    {"number": "3400", "title": 7},
]


@pytest.mark.parametrize("bad", BAD_ENTRIES)
def test_entry_without_number_or_title_is_skipped_recorded_and_warned_about(
    db: Conn, caplog: pytest.LogCaptureFixture, bad: dict[str, JSON]
) -> None:
    with caplog.at_level(logging.WARNING):
        result = load_prints(db, 10, [print_entry("3329"), bad])

    assert (result.prints, result.added, result.updated, result.duplicates) == (1, 1, 0, [])
    assert len(result.failed) == 1
    assert numbers(db) == ["3329"]
    assert warnings_of(caplog)


def test_valid_additional_prints_of_a_bad_entry_are_still_loaded(db: Conn) -> None:
    parent: dict[str, JSON] = {
        "number": "",
        "title": "Zepsuty",
        "additionalPrints": [print_entry("3138-001")],
    }

    result = load_prints(db, 10, [parent])

    assert numbers(db) == ["3138-001"]
    assert (result.prints, result.added, len(result.failed)) == (1, 1, 1)


def test_bad_additional_print_does_not_stop_its_parent_or_siblings(db: Conn) -> None:
    bad: dict[str, JSON] = {"number": "3138-002"}
    parent = print_entry("3138", additionalPrints=[print_entry("3138-001"), bad, print_entry("3138-003")])

    result = load_prints(db, 10, [parent])

    assert numbers(db) == ["3138", "3138-001", "3138-003"]
    assert (result.prints, len(result.failed)) == (3, 1)


# --- the same number twice ---


def test_same_number_with_the_same_content_is_one_row_and_not_reported(db: Conn) -> None:
    def shared() -> dict[str, JSON]:  # "672,672-A-001" sits under both 672 and 672-A, identical
        return print_entry("672,672-A-001", "Opinia", numberAssociated=["672", "672-A"])

    result = load_prints(
        db,
        10,
        [
            print_entry("672", "Projekt", additionalPrints=[shared()]),
            print_entry("672-A", "Autopoprawka", additionalPrints=[shared()]),
        ],
    )

    assert result == PrintLoad(prints=3, added=3, updated=0, duplicates=[], failed=[])
    assert numbers(db) == ["672", "672,672-A-001", "672-A"]


def opinions_777() -> list[JSON]:
    """Two different documents under one number; both have the attachment 777-012.pdf."""
    return [
        print_entry("777-012", "Opinia PIH", changeDate="2026-03-12T09:00:00", numberAssociated=["777"]),
        print_entry("777-012", "Opinia FPP", changeDate="2026-03-10T10:00:00", numberAssociated=["777-A"]),
    ]


@pytest.mark.parametrize("reverse", [False, True], ids=["list order", "reversed list"])
@pytest.mark.parametrize("same_parent", [True, False], ids=["same parent", "different parents"])
def test_attachments_do_not_decide_so_the_earliest_change_date_wins(
    db: Conn, caplog: pytest.LogCaptureFixture, reverse: bool, same_parent: bool
) -> None:
    first, second = opinions_777()
    listing: list[JSON]
    if same_parent:
        children = [first, second]
        children = children[::-1] if reverse else children
        listing = [print_entry("777", additionalPrints=children)]
    else:
        parents: list[JSON] = [
            print_entry("777", additionalPrints=[first]),
            print_entry("777-A", additionalPrints=[second]),
        ]
        listing = parents[::-1] if reverse else parents

    with caplog.at_level(logging.WARNING):
        result = load_prints(db, 10, listing)

    assert row(db, "777-012")[1] == "Opinia FPP"  # 10 March, the earlier one
    assert row(db, "777-012")[6] == ["777-A"]  # the whole row is the winner's, not a mix
    assert result.duplicates == ["777-012"]
    assert result.failed == []
    assert numbers(db) == (["777", "777-012"] if same_parent else ["777", "777-012", "777-A"])
    assert (result.prints, result.added) == (len(table(db)), len(table(db)))
    assert any("777-012" in message for message in warnings_of(caplog))


@pytest.mark.parametrize("reverse", [False, True], ids=["list order", "reversed list"])
def test_attachment_named_after_the_number_beats_an_earlier_change_date(db: Conn, reverse: bool) -> None:
    # "1816-001" sits under 1816 (its own attachment) and under 1849 (attachment 1849-001.pdf, earlier date)
    ours = print_entry(
        "1816-001", "Opinia do 1816", changeDate="2026-05-20T12:00:00", numberAssociated=["1816"]
    )
    foreign = print_entry(
        " 1816 -001",
        "Opinia do 1849",
        changeDate="2026-05-10T12:00:00",
        attachments=["1849-001.pdf"],
        numberAssociated=["1849"],
    )
    listing: list[JSON] = [
        print_entry("1816", additionalPrints=[ours]),
        print_entry("1849", additionalPrints=[foreign]),
    ]

    result = load_prints(db, 10, listing[::-1] if reverse else listing)

    assert numbers(db) == ["1816", "1816-001", "1849"]
    assert row(db, "1816-001")[1] == "Opinia do 1816"
    assert row(db, "1816-001")[6] == ["1816"]
    assert result == PrintLoad(prints=3, added=3, updated=0, duplicates=["1816-001"], failed=[])


def test_attachment_stem_is_compared_to_the_cleaned_number(db: Conn) -> None:
    # number with stray whitespace, attachment without; and a document of the same name with a longer one
    spaced = print_entry("389 -001", "Właściwy", attachments=["389-001.pdf", "389-001.docx"])
    other = print_entry("389-001", "Obcy", changeDate="2026-01-01T00:00:00", attachments=["389-002.pdf"])

    result = load_prints(db, 10, [other, spaced])

    assert row(db, "389-001")[1] == "Właściwy"
    assert result.duplicates == ["389-001"]


def test_whitespace_in_an_attachment_name_does_not_matter(db: Conn) -> None:
    ours = print_entry("200-A", "Właściwy", attachments=["200-A .pdf"])  # the source has such names
    other = print_entry("200-A", "Obcy", changeDate="2026-01-01T00:00:00", attachments=["201-A.pdf"])

    load_prints(db, 10, [other, ours])

    assert row(db, "200-A")[1] == "Właściwy"


@pytest.mark.parametrize("reverse", [False, True], ids=["list order", "reversed list"])
@pytest.mark.parametrize(("date_a", "winner"), [("2026-10-01T12:52:02", "A"), ("", "B")])
def test_order_does_not_decide_when_change_dates_are_equal_or_missing(
    db: Conn, reverse: bool, date_a: str, winner: str
) -> None:
    copies: list[JSON] = [
        print_entry("900-001", "A", changeDate=date_a),
        print_entry("900-001", "B", changeDate="2026-10-01T12:52:02"),
    ]

    load_prints(db, 10, copies[::-1] if reverse else copies)

    assert row(db, "900-001")[1] == winner


def test_every_dropped_copy_is_reported_and_logged(db: Conn, caplog: pytest.LogCaptureFixture) -> None:
    copies: list[JSON] = [
        print_entry("900-001", f"Wersja {n}", changeDate=f"2026-0{n}-01T08:00:00", attachments=[])
        for n in (3, 1, 2)
    ]

    with caplog.at_level(logging.WARNING):
        result = load_prints(db, 10, copies)

    assert row(db, "900-001")[1] == "Wersja 1"
    assert result == PrintLoad(prints=1, added=1, updated=0, duplicates=["900-001", "900-001"], failed=[])
    assert len([m for m in warnings_of(caplog) if "900-001" in m]) >= 2


def test_second_load_of_a_source_with_duplicates_changes_nothing(db: Conn) -> None:
    listing: list[JSON] = [print_entry("777", additionalPrints=opinions_777())]
    first = load_prints(db, 10, listing)
    before = versions(db)

    again = load_prints(db, 10, listing)

    assert again == PrintLoad(prints=first.prints, added=0, updated=0, duplicates=first.duplicates, failed=[])
    assert versions(db) == before


# --- reloading ---


def test_second_load_adds_and_updates_nothing_and_writes_nothing(db: Conn) -> None:
    first = load_prints(db, 10, three_prints())
    before_rows, before_versions = table(db), versions(db)

    again = load_prints(db, 10, three_prints())

    assert first.added == 3
    assert again == PrintLoad(prints=3, added=0, updated=0, duplicates=[], failed=[])
    assert table(db) == before_rows
    assert versions(db) == before_versions


def test_same_values_written_differently_are_not_an_update(db: Conn) -> None:
    load_prints(db, 10, [print_entry("389-001", "Opinia o projekcie", processPrint=["389"])])
    before = versions(db)

    again = load_prints(
        db, 10, [print_entry("389 -001\r\n", "Opinia  o\r\nprojekcie ", processPrint=[" 389"])]
    )

    assert (again.added, again.updated) == (0, 0)
    assert versions(db) == before


@pytest.mark.parametrize(
    ("changed", "column"),
    [
        ({"title": "Opinia po zmianach"}, 1),
        ({"documentDate": "2026-09-26"}, 2),
        ({"deliveryDate": "2026-09-29"}, 3),
        ({"changeDate": "2026-10-02T08:00:00"}, 4),
        ({"processPrint": ["3138", "3329"]}, 5),
        ({"numberAssociated": ["3138", "3329"]}, 6),
    ],
    ids=["title", "documentDate", "deliveryDate", "changeDate", "processPrint", "numberAssociated"],
)
def test_changed_value_updates_only_that_row(db: Conn, changed: dict[str, JSON], column: int) -> None:
    load_prints(db, 10, three_prints())
    before_rows, before_versions = table(db), versions(db)
    listing = three_prints()
    parent = listing[0]
    assert isinstance(parent, dict) and isinstance(parent["additionalPrints"], list)
    opinion = parent["additionalPrints"][0]
    assert isinstance(opinion, dict)
    opinion.update(changed)

    result = load_prints(db, 10, listing)

    assert result == PrintLoad(prints=3, added=0, updated=1, duplicates=[], failed=[])
    after_rows, after_versions = table(db), versions(db)
    changed_row = [i for i, (a, b) in enumerate(zip(before_rows, after_rows, strict=True)) if a != b]
    assert [after_rows[i][0] for i in changed_row] == ["3138-001"]
    assert before_rows[changed_row[0]][column] != after_rows[changed_row[0]][column]
    assert [n for n in after_versions if after_versions[n] != before_versions[n]] == ["3138-001"]


def test_new_and_changed_rows_are_counted_apart(db: Conn) -> None:
    load_prints(db, 10, three_prints())
    listing = three_prints()
    listing[1] = print_entry("3329", "Poselski projekt ustawy - nowy tytuł", processPrint=["3329"])
    listing.append(print_entry("3400", "Nowy druk"))

    result = load_prints(db, 10, listing)

    assert result == PrintLoad(prints=4, added=1, updated=1, duplicates=[], failed=[])


def test_missing_date_that_appears_later_is_an_update(db: Conn) -> None:
    without_date = print_entry("3400")
    del without_date["changeDate"]
    load_prints(db, 10, [without_date])
    before = versions(db)

    unchanged = load_prints(db, 10, [without_date])
    filled = load_prints(db, 10, [print_entry("3400")])

    assert (unchanged.added, unchanged.updated) == (0, 0)
    assert filled == PrintLoad(prints=1, added=0, updated=1, duplicates=[], failed=[])
    assert row(db, "3400")[4] == datetime(2026, 10, 1, 10, 52, 2, tzinfo=UTC)
    assert versions(db) != before


def test_row_missing_from_the_list_stays(db: Conn) -> None:
    load_prints(db, 10, three_prints())
    before = versions(db)

    result = load_prints(db, 10, three_prints()[:1])  # 3329 withdrawn from the list

    assert result == PrintLoad(prints=2, added=0, updated=0, duplicates=[], failed=[])
    assert numbers(db) == ["3138", "3138-001", "3329"]
    assert versions(db) == before


def test_other_terms_are_never_touched(db: Conn) -> None:
    load_prints(db, 9, [print_entry("3138", "Druk z poprzedniej kadencji", processPrint=["1"])])
    before_rows, before_versions = table(db, 9), versions(db, 9)

    result = load_prints(db, 10, three_prints())

    assert result == PrintLoad(prints=3, added=3, updated=0, duplicates=[], failed=[])  # same number: new row
    assert numbers(db, 9) == ["3138"]
    assert table(db, 9) == before_rows
    assert versions(db, 9) == before_versions
    assert row(db, "3138", 10)[1] == "Rządowy projekt ustawy"


def test_a_failure_in_the_middle_stores_nothing(autocommit_db: Conn) -> None:
    # autocommit: without a transaction of its own every row would be stored at once.
    # A NUL character cannot be stored in a text column: the database refuses the last print.
    listing: list[JSON] = [*three_prints(), print_entry("9999", "Tytuł z \x00 w środku")]

    with pytest.raises(psycopg.Error):
        load_prints(autocommit_db, 10, listing)

    assert table(autocommit_db) == []


# --- load_cache ---


def write_cache(raw_dir: Path, prints: JSON | None) -> None:
    term_dir = raw_dir / "term10"
    term_dir.mkdir(parents=True, exist_ok=True)
    mp: JSON = {
        "id": 1,
        "firstName": "Jan",
        "lastName": "Kowalski",
        "firstLastName": "Jan Kowalski",
        "active": True,
        "club": "KO",
    }
    (term_dir / "MP.json").write_text(json.dumps([mp]), encoding="utf-8")
    (term_dir / "proceedings.json").write_text(
        json.dumps([{"number": 69, "title": "69. Posiedzenie Sejmu RP"}]), encoding="utf-8"
    )
    if prints is not None:
        (term_dir / "prints.json").write_text(json.dumps(prints), encoding="utf-8")


def test_load_cache_loads_the_prints(db: Conn, tmp_path: Path) -> None:
    write_cache(tmp_path, three_prints())

    result = load_cache(db, tmp_path, 10)

    assert result.prints == PrintLoad(prints=3, added=3, updated=0, duplicates=[], failed=[])
    assert (result.mps.total, result.sittings) == (1, 1)
    assert numbers(db) == ["3138", "3138-001", "3329"]


def test_load_cache_twice_adds_and_updates_no_prints(db: Conn, tmp_path: Path) -> None:
    write_cache(tmp_path, three_prints())
    load_cache(db, tmp_path, 10)

    again = load_cache(db, tmp_path, 10)

    assert again.prints == PrintLoad(prints=3, added=0, updated=0, duplicates=[], failed=[])


def test_load_cache_without_prints_json_loads_the_rest_with_a_warning(
    db: Conn, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_cache(tmp_path, None)

    with caplog.at_level(logging.WARNING):
        result = load_cache(db, tmp_path, 10)

    assert result.prints is None
    assert (result.mps.total, result.sittings) == (1, 1)
    assert any("prints" in message for message in warnings_of(caplog))
    assert table(db) == []


# --- main ---


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, str]]:
    """A committed throw-away database and a raw dir, both given to main() through the environment."""
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        monkeypatch.setenv("SEJM_DATABASE_URL", url)
        monkeypatch.setenv("SEJM_RAW_DIR", str(tmp_path))
        monkeypatch.setenv("SEJM_TERM", "10")
        yield tmp_path, url


def stored_numbers(url: str) -> list[str]:
    with psycopg.connect(url) as conn:
        return [r[0] for r in conn.execute("SELECT number FROM print ORDER BY number")]


def test_main_prints_the_number_of_prints_and_exits_0(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_cache(raw_dir, three_prints())

    assert main() == 0

    out = capsys.readouterr().out
    assert re.search(r"\b3 prints\b", out), out
    assert "0 skipped" in out
    assert stored_numbers(url) == ["3138", "3138-001", "3329"]


def test_main_duplicates_in_the_source_do_not_make_the_exit_code_1(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_cache(raw_dir, [print_entry("777", additionalPrints=opinions_777())])

    assert main() == 0

    out = capsys.readouterr().out
    assert re.search(r"\b2 prints\b", out), out
    assert "0 skipped" in out
    assert stored_numbers(url) == ["777", "777-012"]


def test_main_failed_prints_count_as_skipped_and_the_rest_is_stored(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_cache(raw_dir, [*three_prints(), {"number": "3400"}])  # no title

    assert main() == 1

    out = capsys.readouterr().out
    assert re.search(r"\b3 prints\b", out), out
    assert "1 skipped" in out
    assert stored_numbers(url) == ["3138", "3138-001", "3329"]


def test_main_without_prints_json_still_succeeds(cli: tuple[Path, str]) -> None:
    raw_dir, url = cli
    write_cache(raw_dir, None)

    assert main() == 0
    assert stored_numbers(url) == []
