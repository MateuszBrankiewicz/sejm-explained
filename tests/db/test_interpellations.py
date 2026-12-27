"""Interpellations in the database: schema, club of the authors, loading from the raw cache.

Contract under test (migration 003_interpellation.sql, sejm.db.interpellations, sejm.db.load):
- interpellation: one row per (term, num); sent_date and paragraphs may be NULL (no text, or not downloaded)
- interpellation_author: MPs in the order of `from`, position from 0; interpellation_reply: seq from 0 in
  the order of the list, key NULL for a prolongation, a key is unique within a term
- view interpellation_author_club(term, num, mp_id, club_id): club of each author on receipt_date
- load_interpellations(conn, raw_dir, term) -> InterpellationLoad(total, added, updated, without_text, failed)
    - reads term{term}/interpellations.json and the bodies next to it, in one transaction
    - recipients from `to` (not recipientDetails); source_url: rel="web-description" for the question,
      rel="web-body" for a reply (NULL for a prolongation, which has no page); lastModified is Warsaw time
    - total: interpellations of the list now in the database; added: new ones; updated: those with any
      change in their row, authors or replies, each counted once. Only differences are written
    - without_text: interpellations stored without paragraphs. A body that is not downloaded is no failure
    - replies are written one by one, matched by their key (a prolongation, which has none, by its content):
      only a reply that changed or moved is written
      (what each change leaves in row_history: tests/db/test_row_history.py)
    - stored text is never replaced by NULL; the text of a reply follows its key, not its place in the list
      (a real answer is listed before the prolongations that came first)
    - an unknown MP or a malformed entry: the interpellation is skipped as a whole, with a message in
      `failed` that has its number. A body that does not parse: also in `failed`, the rest is loaded
    - an interpellation missing from the list stays, a reply missing from its interpellation is deleted
    - other terms are never touched
- load_cache(...) -> CacheLoad(..., interpellations): None with a warning when there is no list file
- main(): "N interpellations" in the summary line; `failed` count as skipped (exit code 1)
"""

import json
import logging
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg import errors, sql

from sejm.db.interpellations import InterpellationLoad, load_interpellations
from sejm.db.load import load_cache, load_mps, main
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.jsontypes import JSON

from .conftest import temp_database

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
Row = tuple[object, ...]
TABLES = ("interpellation", "interpellation_author", "interpellation_reply")


# --- databases ---


def seed(conn: Conn) -> None:
    for term in (9, 10):
        for mp_id in (1, 23, 332):
            conn.execute(
                "INSERT INTO mp (term, id, first_name, last_name, full_name, active)"
                " VALUES (%s, %s, 'Jan', 'Kowalski', 'Jan Kowalski', true)",
                (term, mp_id),
            )
        conn.execute(
            "INSERT INTO club (term, id, name) VALUES (%s, 'A', 'Klub A'), (%s, 'B', 'B')", (term,) * 2
        )


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """MPs 1, 23 and 332; everything is rolled back after the test."""
    with psycopg.connect(database_url) as conn:
        seed(conn)
        yield conn
        conn.rollback()


@pytest.fixture
def autocommit_db() -> Iterator[Conn]:
    """A database of its own, in autocommit mode: only a transaction opened by the code under test counts."""
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        with psycopg.connect(url, autocommit=True) as conn:
            seed(conn)
            yield conn


# --- the raw cache ---


def link(rel: str, href: str) -> JSON:
    return {"rel": rel, "href": href}


def question_url(num: int) -> str:
    return f"https://sejm.gov.pl/sejm10.nsf/interpelacja.xsp?typ=int&nr={num}"


def reply_url(key: str) -> str:
    return f"https://sejm.gov.pl/sejm10.nsf/interpelacjaTresc.xsp?key={key}"


def interpellation(num: int, *replies: JSON, **fields: JSON) -> dict[str, JSON]:
    return {
        "num": num,
        "term": 10,
        "title": f"Interpelacja w sprawie nr {num}",
        "receiptDate": "2026-02-28",
        "sentDate": "2026-03-05",
        "lastModified": "2026-04-01T15:23:02",
        "from": ["332", "023"],
        "to": ["minister zdrowia", "minister cyfryzacji"],
        "recipientDetails": [{"name": "minister cyfryzacji", "sent": "2026-03-05", "answerDelayedDays": 0}],
        "links": [
            link("web-description", question_url(num)),
            link("web-body", reply_url(f"Q{num}")),
            link("body", f"https://api.sejm.gov.pl/sejm/term10/interpellations/{num}/body"),
        ],
        "replies": list(replies),
        "answerDelayedDays": 0,
        **fields,
    }


def signed_by(*ids: JSON) -> dict[str, JSON]:
    """The `from` field: a keyword of Python, so it cannot be a plain argument."""
    return {"from": list(ids)}


def reply(key: str, **fields: JSON) -> dict[str, JSON]:
    return {
        "key": key,
        "from": "Minister Jan Nowak",
        "receiptDate": "2026-03-24",
        "lastModified": "2026-03-25T22:00:11",
        "prolongation": False,
        "onlyAttachment": False,
        "links": [link("web-body", reply_url(key)), link("body", f"https://api.sejm.gov.pl/{key}/body")],
        **fields,
    }


def prolongation(day: str = "2026-03-20") -> dict[str, JSON]:
    return {
        "from": "podsekretarz stanu - Anna Nowak",
        "receiptDate": day,
        "lastModified": f"{day}T00:00:00",
        "prolongation": True,
        "onlyAttachment": False,
        "links": [],
    }


def two() -> list[JSON]:
    """7 with an answer and a prolongation, 8 with a PDF answer."""
    return [
        interpellation(7, reply("AAA111"), prolongation()),
        interpellation(8, reply("PDF888", onlyAttachment=True)),
    ]


def write_list(raw_dir: Path, *entries: JSON, term: int = 10) -> None:
    path = raw_dir / f"term{term}/interpellations.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries), encoding="utf-8")


def body_file(raw_dir: Path, num: int, key: str | None = None, term: int = 10) -> Path:
    base = raw_dir / f"term{term}/interpellations/{num}"
    return (base if key is None else base / "reply" / key) / "body.html"


def write_body(raw_dir: Path, num: int, *texts: str, key: str | None = None, term: int = 10) -> None:
    heading = f"Interpelacja nr {num}" if key is None else f"Odpowiedź na interpelację nr {num}"
    content = "\n".join(f"<p>{t}</p>" for t in texts)
    path = body_file(raw_dir, num, key, term)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"<html><body>\n<h1>{heading}</h1>\n{content}\n</body></html>", encoding="utf-8")


def write_two(raw_dir: Path) -> None:
    """The list of two() with every body."""
    write_list(raw_dir, *two())
    write_body(raw_dir, 7, "Pytanie 7", "Czy?")
    write_body(raw_dir, 7, "Odpowiedź A", key="AAA111")
    write_body(raw_dir, 8, "Pytanie 8")


# --- reading back ---


def rows(db: Conn, table: str, columns: str, order: str, term: int = 10) -> list[Row]:
    query = f"SELECT {columns} FROM {table} WHERE term = %s ORDER BY {order}"
    return db.execute(query.encode(), (term,)).fetchall()


def nums(db: Conn, term: int = 10) -> list[object]:
    return [r[0] for r in rows(db, "interpellation", "num", "num", term)]


def authors(db: Conn, num: int) -> list[Row]:
    found = rows(db, "interpellation_author", "num, position, mp_id", "num, position")
    return [r[1:] for r in found if r[0] == num]


def replies(db: Conn, num: int) -> list[Row]:
    """(seq, key, paragraphs) of each reply."""
    found = rows(db, "interpellation_reply", "num, seq, key, paragraphs", "num, seq")
    return [r[1:] for r in found if r[0] == num]


def text(db: Conn, num: int) -> object:
    [found] = [r[1] for r in rows(db, "interpellation", "num, paragraphs", "num") if r[0] == num]
    return found


def content(db: Conn, term: int = 10) -> list[list[Row]]:
    """Every row of the three tables."""
    return [
        db.execute(
            sql.SQL("SELECT to_jsonb(t) FROM {} t WHERE term = %s ORDER BY to_jsonb(t)").format(
                sql.Identifier(table)
            ),
            (term,),
        ).fetchall()
        for table in TABLES
    ]


def versions(db: Conn, table: str, term: int = 10) -> list[Row]:
    """(num, physical identity) of each row: a row that was written again gets a new ctid / xmin."""
    return rows(db, table, "num, xmin::text, ctid::text", "num, ctid", term)


def all_versions(db: Conn, term: int = 10) -> list[list[Row]]:
    return [versions(db, table, term) for table in TABLES]


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# --- schema ---


def insert_interpellation(
    conn: Conn, num: int = 1, term: int = 10, values: dict[str, object] | None = None
) -> None:
    row: dict[str, object] = {
        "term": term,
        "num": num,
        "title": "Interpelacja w sprawie czegoś",
        "receipt_date": date(2026, 2, 28),
        "last_modified": datetime(2026, 4, 1, tzinfo=UTC),
        "recipients": ["minister zdrowia"],
        "source_url": "https://sejm.gov.pl/",
        **(values or {}),
    }
    insert(conn, "interpellation", row)


def insert_author(conn: Conn, mp_id: int, position: int = 0, num: int = 1) -> None:
    insert(conn, "interpellation_author", {"term": 10, "num": num, "mp_id": mp_id, "position": position})


def insert_reply(conn: Conn, seq: int, key: str | None, num: int = 1, term: int = 10) -> None:
    row: dict[str, object] = {
        "term": term,
        "num": num,
        "seq": seq,
        "key": key,
        "author": "Minister",
        "receipt_date": date(2026, 3, 24),
        "last_modified": datetime(2026, 3, 25, tzinfo=UTC),
        "prolongation": key is None,
        "only_attachment": False,
    }
    insert(conn, "interpellation_reply", row)


def insert(conn: Conn, table: str, row: dict[str, object]) -> None:
    conn.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(table),
            sql.SQL(", ").join(map(sql.Identifier, row)),
            sql.SQL(", ").join([sql.Placeholder()] * len(row)),
        ),
        list(row.values()),
    )


def test_migration_is_the_third_file(empty_database_url: str) -> None:
    assert apply_migrations(empty_database_url, MIGRATIONS_DIR)[:3] == [
        "001_initial.sql",
        "002_chunk.sql",
        "003_interpellation.sql",
    ]


def test_only_sent_date_and_text_may_be_missing(db: Conn) -> None:
    insert_interpellation(db)  # neither of them given

    assert rows(db, "interpellation", "num, sent_date, paragraphs", "num") == [(1, None, None)]
    for column in ("title", "receipt_date", "last_modified", "recipients", "source_url"):
        with pytest.raises(errors.NotNullViolation), db.transaction():
            insert_interpellation(db, 2, values={column: None})


def test_number_is_unique_within_a_term(db: Conn) -> None:
    insert_interpellation(db, 1, term=9)
    insert_interpellation(db, 1, term=10)

    with pytest.raises(errors.UniqueViolation), db.transaction():
        insert_interpellation(db, 1, term=10)


def test_author_is_a_known_mp_of_a_known_interpellation(db: Conn) -> None:
    insert_interpellation(db)
    insert_author(db, 332)

    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        insert_author(db, 999, 1)
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        insert_author(db, 332, num=2)


def test_reply_belongs_to_a_known_interpellation(db: Conn) -> None:
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        insert_reply(db, 0, "AAA111")
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")


def test_reply_key_is_unique_within_a_term_but_may_be_missing(db: Conn) -> None:
    for num, term in ((1, 9), (1, 10), (2, 10)):
        insert_interpellation(db, num, term=term)
    insert_reply(db, 0, None)
    insert_reply(db, 1, None)  # prolongations have no key
    insert_reply(db, 2, "AAA111")
    insert_reply(db, 0, "AAA111", term=9)

    with pytest.raises(errors.UniqueViolation), db.transaction():
        insert_reply(db, 0, "AAA111", num=2)
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")  # also when the constraint is deferrable


def test_authors_are_indexed_by_mp(db: Conn) -> None:
    found = db.execute(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'interpellation_author'"
        " AND indexdef LIKE '%%(term, mp_id%%'"
    ).fetchall()

    assert found, "no index for the interpellations of one MP"


def clubs(db: Conn) -> list[Row]:
    return db.execute(
        "SELECT num, mp_id, club_id FROM interpellation_author_club WHERE term = 10 ORDER BY num, mp_id"
    ).fetchall()


def test_author_club_is_the_one_on_the_receipt_day(db: Conn) -> None:
    db.execute(
        "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source) VALUES"
        " (10, 1, 'A', '[2023-11-13, 2025-03-01)', 'votes'), (10, 1, 'B', '[2025-03-01,)', 'snapshot'),"
        " (9, 1, 'B', '[2019-11-12,)', 'votes')"
    )
    insert_interpellation(db, 1, values={"receipt_date": date(2025, 2, 28), "sent_date": date(2025, 3, 5)})
    insert_interpellation(
        db, 2, values={"receipt_date": date(2025, 3, 1)}
    )  # the day of the change: the new club
    insert_author(db, 1, 0, num=1)
    insert_author(db, 23, 1, num=1)  # no known club: still listed
    insert_author(db, 1, 0, num=2)

    assert clubs(db) == [(1, 1, "A"), (1, 23, None), (2, 1, "B")]


# --- one entry becomes rows ---


def test_fields_are_stored(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=2, added=2, updated=0, without_text=0, failed=[])
    stored = rows(
        db,
        "interpellation",
        "num, title, receipt_date, sent_date, last_modified, recipients, paragraphs, source_url",
        "num",
    )
    assert stored[0] == (
        7,
        "Interpelacja w sprawie nr 7",
        date(2026, 2, 28),
        date(2026, 3, 5),
        datetime(2026, 4, 1, 13, 23, 2, tzinfo=UTC),  # 15:23:02 in Warsaw, summer time
        ["minister zdrowia", "minister cyfryzacji"],  # `to`, not recipientDetails
        ["Pytanie 7", "Czy?"],
        question_url(7),
    )
    assert stored[1][0] == 8


def test_authors_keep_their_order(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, **signed_by("332", "001", "023")))
    load_interpellations(db, tmp_path, 10)

    assert authors(db, 7) == [(0, 332), (1, 1), (2, 23)]


def test_replies_are_stored(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)

    assert rows(
        db,
        "interpellation_reply",
        "num, seq, key, author, receipt_date, last_modified, prolongation, only_attachment, paragraphs,"
        " source_url",
        "num, seq",
    ) == [
        (
            7,
            0,
            "AAA111",
            "Minister Jan Nowak",
            date(2026, 3, 24),
            datetime(2026, 3, 25, 21, 0, 11, tzinfo=UTC),  # winter time
            False,
            False,
            ["Odpowiedź A"],
            reply_url("AAA111"),
        ),
        (
            7,
            1,
            None,
            "podsekretarz stanu - Anna Nowak",
            date(2026, 3, 20),
            datetime(2026, 3, 19, 23, 0, tzinfo=UTC),
            True,
            False,
            None,
            None,
        ),
        (
            8,
            0,
            "PDF888",
            "Minister Jan Nowak",
            date(2026, 3, 24),
            datetime(2026, 3, 25, 21, 0, 11, tzinfo=UTC),
            False,
            True,
            None,
            reply_url("PDF888"),
        ),
    ]


def test_interpellation_not_sent_yet(db: Conn, tmp_path: Path) -> None:
    # 136 of them: no sentDate and no body link.
    entry = interpellation(7, links=[link("web-description", question_url(7))])
    del entry["sentDate"]
    write_list(tmp_path, entry)

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=1, added=1, updated=0, without_text=1, failed=[])
    assert rows(db, "interpellation", "num, sent_date, paragraphs", "num") == [(7, None, None)]


def test_body_not_downloaded_yet_is_not_a_failure(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    body_file(tmp_path, 7).unlink()
    body_file(tmp_path, 7, "AAA111").unlink()

    first = load_interpellations(db, tmp_path, 10)
    assert first == InterpellationLoad(total=2, added=2, updated=0, without_text=1, failed=[])
    assert text(db, 7) is None
    assert replies(db, 7) == [(0, "AAA111", None), (1, None, None)]

    write_two(tmp_path)  # the download went on
    second = load_interpellations(db, tmp_path, 10)
    assert second == InterpellationLoad(total=2, added=0, updated=1, without_text=0, failed=[])
    assert text(db, 7) == ["Pytanie 7", "Czy?"]
    assert replies(db, 7) == [(0, "AAA111", ["Odpowiedź A"]), (1, None, None)]


# --- entries that cannot be loaded ---


def mentions(messages: list[str], num: int) -> bool:
    return len(messages) == 1 and re.search(rf"\b{num}\b", messages[0]) is not None


def test_unknown_mp_skips_the_whole_interpellation(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(4711, reply("BBB222"), **signed_by("332", "499")), *two())

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added, result.updated) == (2, 2, 0)
    assert mentions(result.failed, 4711)
    assert nums(db) == [7, 8]
    assert authors(db, 4711) == []
    assert replies(db, 4711) == []


@pytest.mark.parametrize(
    "changed",
    [
        {"title": None},
        {"receiptDate": None},
        {"receiptDate": "28-02-2026"},
        {"lastModified": None},
        {"lastModified": "wczoraj"},
        {"from": None},
        {"from": ["pose\u0142"]},
        {"from": [None]},
        {"to": None},
        {"to": [5]},
        {"links": [link("body", "https://api.sejm.gov.pl/")]},
        {"replies": None},
        {"replies": ["?"]},
        {"replies": [reply("BBB222", receiptDate=None)]},
        {"replies": [reply("BBB222", lastModified="wczoraj")]},
        {"replies": [reply("BBB222", prolongation=None)]},
    ],
    ids=str,
)
def test_malformed_entry_is_skipped_as_a_whole(db: Conn, tmp_path: Path, changed: dict[str, JSON]) -> None:
    write_list(tmp_path, interpellation(4711, **changed), *two())

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added, result.updated) == (2, 2, 0)
    assert mentions(result.failed, 4711), result.failed
    assert nums(db) == [7, 8]
    assert authors(db, 4711) == []
    assert replies(db, 4711) == []


@pytest.mark.parametrize("entry", ["?", None, {}, {**interpellation(5), "num": "5"}], ids=str)
def test_entry_without_a_number_is_reported(db: Conn, tmp_path: Path, entry: JSON) -> None:
    write_list(tmp_path, entry, *two())

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, len(result.failed)) == (2, 1)
    assert nums(db) == [7, 8]


def test_stored_interpellation_that_became_malformed_is_left_alone(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    before = all_versions(db)
    write_list(tmp_path, interpellation(7, title="Nowy", **signed_by("499")), two()[1])

    result = load_interpellations(db, tmp_path, 10)

    assert (result.added, result.updated) == (0, 0)
    assert mentions(result.failed, 7)
    assert all_versions(db) == before


def test_body_that_does_not_parse_is_reported_and_the_rest_is_loaded(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    body_file(tmp_path, 7).write_text("<h1>Interpelacja nr 70</h1><p>a</p>", encoding="utf-8")

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added) == (2, 2)
    assert mentions(result.failed, 7)
    assert text(db, 7) is None
    assert authors(db, 7) == [(0, 332), (1, 23)]
    assert replies(db, 7) == [(0, "AAA111", ["Odpowiedź A"]), (1, None, None)]


def test_reply_body_that_does_not_parse_is_reported_and_the_rest_is_loaded(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    body_file(tmp_path, 7, "AAA111").write_text("<p>bez nagłówka</p>", encoding="utf-8")

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added, result.without_text) == (2, 2, 0)
    assert mentions(result.failed, 7)
    assert text(db, 7) == ["Pytanie 7", "Czy?"]
    assert replies(db, 7) == [(0, "AAA111", None), (1, None, None)]


def test_body_with_a_nul_character_is_reported_and_the_rest_is_loaded(db: Conn, tmp_path: Path) -> None:
    # PostgreSQL cannot store it: one bad file must not roll back the whole load.
    write_two(tmp_path)
    write_body(tmp_path, 7, "Pytanie \x00 7")

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added) == (2, 2)
    assert mentions(result.failed, 7)
    assert text(db, 7) is None
    assert text(db, 8) == ["Pytanie 8"]


@pytest.mark.parametrize(
    "entry",
    [
        interpellation(7),
        interpellation(4711, **signed_by("332", "332")),
        interpellation(4711, reply("BBB222"), reply("BBB222")),
    ],
    ids=["number twice", "MP twice", "reply key twice"],
)
def test_duplicates_are_reported_and_the_rest_is_loaded(
    db: Conn, tmp_path: Path, entry: dict[str, JSON]
) -> None:
    write_list(tmp_path, *two(), entry)

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added, len(result.failed)) == (2, 2, 1)
    assert nums(db) == [7, 8]


def test_failure_in_the_middle_stores_nothing(autocommit_db: Conn, tmp_path: Path) -> None:
    # autocommit: without a transaction of its own every statement would be stored at once.
    # A NUL character cannot be stored in a text column: the database refuses the last reply.
    write_list(tmp_path, *two(), interpellation(9, reply("NUL999", **{"from": "Minister \x00"})))

    with pytest.raises(psycopg.Error):
        load_interpellations(autocommit_db, tmp_path, 10)

    assert content(autocommit_db) == [[], [], []]


# --- reloading ---


def test_second_load_adds_and_updates_nothing_and_writes_nothing(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    before = all_versions(db)

    again = load_interpellations(db, tmp_path, 10)

    assert again == InterpellationLoad(total=2, added=0, updated=0, without_text=0, failed=[])
    assert all_versions(db) == before


def test_time_in_the_repeated_hour_of_the_clock_change_is_not_an_update(db: Conn, tmp_path: Path) -> None:
    # 2025-10-26 02:30 happens twice in Warsaw; Python never calls such a time equal to one in another zone.
    entry = interpellation(7, lastModified="2025-10-26T02:30:00")
    write_list(tmp_path, entry)
    load_interpellations(db, tmp_path, 10)

    assert load_interpellations(db, tmp_path, 10).updated == 0


def test_fields_that_are_not_stored_make_no_update(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    before = all_versions(db)
    first, second = two()
    assert isinstance(first, dict)
    write_list(tmp_path, {**first, "recipientDetails": [], "answerDelayedDays": 9}, second)

    assert load_interpellations(db, tmp_path, 10).updated == 0
    assert all_versions(db) == before


@pytest.mark.parametrize(
    ("changed", "table", "column", "value"),
    [
        (
            {"title": "Interpelacja w sprawie innej"},
            "interpellation",
            "title",
            "Interpelacja w sprawie innej",
        ),
        ({"receiptDate": "2026-02-27"}, "interpellation", "receipt_date", date(2026, 2, 27)),
        ({"sentDate": "2026-03-06"}, "interpellation", "sent_date", date(2026, 3, 6)),
        (
            {"lastModified": "2026-04-02T12:00:00"},
            "interpellation",
            "last_modified",
            datetime(2026, 4, 2, 10, tzinfo=UTC),
        ),
        ({"to": ["minister zdrowia"]}, "interpellation", "recipients", ["minister zdrowia"]),
        (
            {"links": [link("web-description", "https://sejm.gov.pl/nowy")]},
            "interpellation",
            "source_url",
            "https://sejm.gov.pl/nowy",
        ),
    ],
    ids=["title", "receiptDate", "sentDate", "lastModified", "to", "links"],
)
def test_changed_field_updates_only_that_row(
    db: Conn, tmp_path: Path, changed: dict[str, JSON], table: str, column: str, value: object
) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    before = all_versions(db)
    first, second = two()
    assert isinstance(first, dict)
    write_list(tmp_path, {**first, **changed}, second)

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=2, added=0, updated=1, without_text=0, failed=[])
    assert rows(db, table, f"num, {column}", "num")[0] == (7, value)
    after = all_versions(db)
    assert after[1:] == before[1:]  # authors and replies are the same
    assert [r for r in after[0] if r[0] == 8] == [r for r in before[0] if r[0] == 8]


@pytest.mark.parametrize(
    ("ids", "stored"),
    [
        (["023", "332"], [(0, 23), (1, 332)]),
        (["332", "023", "001"], [(0, 332), (1, 23), (2, 1)]),
        (["023"], [(0, 23)]),
    ],
    ids=["order", "added", "removed"],
)
def test_changed_authors_are_an_update(db: Conn, tmp_path: Path, ids: list[JSON], stored: list[Row]) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    before = all_versions(db)
    first, second = two()
    assert isinstance(first, dict)
    write_list(tmp_path, {**first, "from": ids}, second)

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=2, added=0, updated=1, without_text=0, failed=[])
    assert authors(db, 7) == stored
    assert authors(db, 8) == [(0, 332), (1, 23)]
    after = all_versions(db)
    assert (after[0], after[2]) == (before[0], before[2])
    assert [r for r in after[1] if r[0] == 8] == [r for r in before[1] if r[0] == 8]


@pytest.mark.parametrize(
    ("changed", "column", "value"),
    [
        ({"from": "Wiceminister"}, "author", "Wiceminister"),
        ({"receiptDate": "2026-03-23"}, "receipt_date", date(2026, 3, 23)),
        (
            {"lastModified": "2026-04-02T12:00:00"},
            "last_modified",
            datetime(2026, 4, 2, 10, tzinfo=UTC),
        ),
        ({"onlyAttachment": False}, "only_attachment", False),
        ({"links": [link("web-body", "https://sejm.gov.pl/nowy")]}, "source_url", "https://sejm.gov.pl/nowy"),
    ],
    ids=["from", "receiptDate", "lastModified", "onlyAttachment", "links"],
)
def test_changed_reply_is_an_update(
    db: Conn, tmp_path: Path, changed: dict[str, JSON], column: str, value: object
) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    before = all_versions(db)
    write_list(
        tmp_path,
        two()[0],
        interpellation(8, reply("PDF888", **{"onlyAttachment": True, **changed})),
    )

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=2, added=0, updated=1, without_text=0, failed=[])
    assert rows(db, "interpellation_reply", f"num, {column}", "num, seq")[-1] == (8, value)
    after = all_versions(db)
    assert after[:2] == before[:2]
    assert [r for r in after[2] if r[0] == 7] == [r for r in before[2] if r[0] == 7]


def test_corrected_reply_text_is_an_update(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    write_body(tmp_path, 7, "Odpowiedź A po korekcie", key="AAA111")

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=2, added=0, updated=1, without_text=0, failed=[])
    assert replies(db, 7) == [(0, "AAA111", ["Odpowiedź A po korekcie"]), (1, None, None)]


def test_several_changes_in_one_interpellation_count_once(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    changed = interpellation(7, reply("AAA111", **{"from": "Inny"}), title="Nowy", **signed_by("001"))
    write_list(tmp_path, changed, two()[1], interpellation(9))

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added, result.updated) == (3, 1, 1)


# --- text that is already stored ---


@pytest.mark.parametrize("broken", [False, True], ids=["files gone", "files broken"])
def test_stored_text_is_not_replaced_by_nothing(db: Conn, tmp_path: Path, broken: bool) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    first, second = two()
    assert isinstance(first, dict)
    changed_reply = reply("AAA111", **{"from": "Inny minister"})
    write_list(tmp_path, {**first, "title": "Nowy tytuł", "replies": [changed_reply]}, second)
    for path in (body_file(tmp_path, 7), body_file(tmp_path, 7, "AAA111"), body_file(tmp_path, 8)):
        if broken:
            path.write_text("<html>maintenance</html>", encoding="utf-8")
        else:
            path.unlink()

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added, result.updated, result.without_text) == (2, 0, 1, 0)
    assert bool(result.failed) == broken
    assert rows(db, "interpellation", "title, paragraphs", "num")[0] == ("Nowy tytuł", ["Pytanie 7", "Czy?"])
    assert text(db, 8) == ["Pytanie 8"]
    assert rows(db, "interpellation_reply", "author, paragraphs", "num, seq")[0] == (
        "Inny minister",
        ["Odpowiedź A"],
    )


def test_reply_that_becomes_a_pdf_keeps_its_text(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, reply("AAA111", onlyAttachment=True), prolongation()), two()[1])

    load_interpellations(db, tmp_path, 10)

    assert replies(db, 7)[0] == (0, "AAA111", ["Odpowiedź A"])


def test_page_without_text_does_not_replace_stored_text(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    write_body(tmp_path, 7)
    write_body(tmp_path, 7, key="AAA111")

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=2, added=0, updated=0, without_text=0, failed=[])
    assert text(db, 7) == ["Pytanie 7", "Czy?"]
    assert replies(db, 7)[0] == (0, "AAA111", ["Odpowiedź A"])


def test_page_without_text_is_stored_as_no_text(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7))
    write_body(tmp_path, 7)

    assert load_interpellations(db, tmp_path, 10).without_text == 1
    assert text(db, 7) is None


def keys(db: Conn) -> dict[object, list[object]]:
    found: dict[object, list[object]] = {}
    for num, key in rows(db, "interpellation_reply", "num, key", "num, seq"):
        found.setdefault(num, []).append(key)
    return found


def test_reply_can_move_to_another_interpellation(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111")), interpellation(8))
    load_interpellations(db, tmp_path, 10)
    write_list(tmp_path, interpellation(7), interpellation(8, reply("AAA111")))

    result = load_interpellations(db, tmp_path, 10)

    assert (result.updated, result.failed) == (2, [])
    assert keys(db) == {8: ["AAA111"]}


@pytest.mark.parametrize(
    "seventh",
    [[], [interpellation(7, reply("AAA111"), **signed_by("499"))], [interpellation(7, reply("AAA111"))]],
    ids=["not on the list", "malformed", "still has it"],
)
def test_reply_key_of_another_interpellation_skips_only_the_new_one(
    db: Conn, tmp_path: Path, seventh: list[JSON]
) -> None:
    # A key is unique in the database: a conflict must not roll back the whole load.
    write_list(tmp_path, interpellation(7, reply("AAA111")))
    load_interpellations(db, tmp_path, 10)
    write_list(tmp_path, *seventh, interpellation(8, reply("AAA111")), interpellation(9, reply("CCC333")))

    result = load_interpellations(db, tmp_path, 10)

    assert any(re.search(r"\b8\b", message) for message in result.failed)
    assert nums(db) == [7, 9]
    assert keys(db) == {7: ["AAA111"], 9: ["CCC333"]}


def test_skipped_interpellation_keeps_its_stored_keys_from_the_others(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111")), interpellation(8, reply("BBB222")))
    load_interpellations(db, tmp_path, 10)
    # 8 loses to 7 over BBB222 and is skipped, so its stored row still holds BBB222: 7 has to wait too.
    write_list(
        tmp_path, interpellation(7, reply("BBB222")), interpellation(8, reply("BBB222")), interpellation(9)
    )

    result = load_interpellations(db, tmp_path, 10)

    assert (result.total, result.added, len(result.failed)) == (1, 1, 2)
    assert keys(db) == {7: ["AAA111"], 8: ["BBB222"]}


def test_text_follows_the_key_when_the_replies_move(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111"), prolongation()))
    write_body(tmp_path, 7, "Odpowiedź A", key="AAA111")
    load_interpellations(db, tmp_path, 10)
    body_file(tmp_path, 7, "AAA111").unlink()
    # The new answer is not downloaded yet: it must not take the text of the one that was in its place.
    write_list(tmp_path, interpellation(7, reply("BBB222"), reply("AAA111"), prolongation()))

    result = load_interpellations(db, tmp_path, 10)

    assert (result.updated, result.failed) == (1, [])
    assert replies(db, 7) == [(0, "BBB222", None), (1, "AAA111", ["Odpowiedź A"]), (2, None, None)]


def test_replies_can_change_places(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111"), reply("BBB222")))
    write_body(tmp_path, 7, "Odpowiedź A", key="AAA111")
    write_body(tmp_path, 7, "Odpowiedź B", key="BBB222")
    load_interpellations(db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, reply("BBB222"), reply("AAA111")))

    result = load_interpellations(db, tmp_path, 10)

    assert (result.updated, result.failed) == (1, [])
    assert replies(db, 7) == [(0, "BBB222", ["Odpowiedź B"]), (1, "AAA111", ["Odpowiedź A"])]


# --- replies are written one by one ---


def reply_versions(db: Conn, num: int) -> dict[object, Row]:
    """Physical identity of each reply of an interpellation, by its seq."""
    found = rows(db, "interpellation_reply", "num, seq, xmin::text, ctid::text", "num, seq")
    return {r[1]: r[2:] for r in found if r[0] == num}


@pytest.mark.parametrize(
    ("after", "stored", "untouched"),
    [
        (
            [reply("AAA111"), reply("BBB222", **{"from": "Inny"}), prolongation()],
            ["AAA111", "BBB222", None],
            {0, 2},
        ),
        ([reply("AAA111"), reply("BBB222"), prolongation("2026-03-21")], ["AAA111", "BBB222", None], {0, 1}),
        (
            [reply("AAA111"), reply("BBB222"), prolongation(), reply("CCC333")],
            ["AAA111", "BBB222", None, "CCC333"],
            {0, 1, 2},
        ),
        ([reply("AAA111"), reply("BBB222")], ["AAA111", "BBB222"], {0, 1}),
        ([reply("AAA111"), reply("CCC333"), prolongation()], ["AAA111", "CCC333", None], {0, 2}),
        ([reply("BBB222"), reply("AAA111"), prolongation()], ["BBB222", "AAA111", None], {2}),
        (
            [reply("CCC333"), reply("AAA111"), reply("BBB222"), prolongation()],
            ["CCC333", "AAA111", "BBB222", None],
            set[int](),
        ),
        ([reply("BBB222"), prolongation()], ["BBB222", None], set[int]()),
    ],
    ids=[
        "changed",
        "prolongation changed",
        "added at the end",
        "last removed",
        "another reply",
        "swapped",
        "shifted by a new one",
        "first removed",
    ],
)
def test_only_changed_replies_are_written(
    db: Conn, tmp_path: Path, after: list[JSON], stored: list[str | None], untouched: set[int]
) -> None:
    texts = {"AAA111": ["Odpowiedź A"], "BBB222": ["Odpowiedź B"]}
    write_body(tmp_path, 7, "Odpowiedź A", key="AAA111")
    write_body(tmp_path, 7, "Odpowiedź B", key="BBB222")
    write_list(tmp_path, interpellation(7, reply("AAA111"), reply("BBB222"), prolongation()))
    load_interpellations(db, tmp_path, 10)
    before = reply_versions(db, 7)
    write_list(tmp_path, interpellation(7, *after))

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=1, added=0, updated=1, without_text=1, failed=[])
    assert replies(db, 7) == [(seq, key, texts.get(key or "")) for seq, key in enumerate(stored)]
    now = reply_versions(db, 7)
    assert {seq for seq in before if now.get(seq) == before[seq]} == untouched


@pytest.mark.parametrize("flag", ["onlyAttachment", "prolongation"])
def test_each_flag_of_a_changed_reply_lands_in_its_own_column(db: Conn, tmp_path: Path, flag: str) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111")))
    load_interpellations(db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, reply("AAA111", **{flag: True})))

    load_interpellations(db, tmp_path, 10)

    assert rows(db, "interpellation_reply", "only_attachment, prolongation", "seq") == [
        (flag == "onlyAttachment", flag == "prolongation")
    ]


def test_text_of_one_reply_does_not_write_the_others(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111"), reply("BBB222"), prolongation()))
    load_interpellations(db, tmp_path, 10)
    before = reply_versions(db, 7)
    write_body(tmp_path, 7, "Odpowiedź B", key="BBB222")

    assert load_interpellations(db, tmp_path, 10).updated == 1

    assert replies(db, 7) == [(0, "AAA111", None), (1, "BBB222", ["Odpowiedź B"]), (2, None, None)]
    now = reply_versions(db, 7)
    assert {seq for seq in before if now[seq] == before[seq]} == {0, 2}


def test_interpellations_can_exchange_replies(db: Conn, tmp_path: Path) -> None:
    # Every old reply has to go before the first new one comes: a key is unique in the whole term.
    write_list(tmp_path, interpellation(7, reply("AAA111")), interpellation(8, reply("BBB222")))
    load_interpellations(db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, reply("BBB222")), interpellation(8, reply("AAA111")))

    result = load_interpellations(db, tmp_path, 10)

    assert (result.updated, result.failed) == (2, [])
    assert keys(db) == {7: ["BBB222"], 8: ["AAA111"]}


# --- what disappears from the source ---


def test_interpellation_missing_from_the_list_stays(db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    before = all_versions(db)
    write_list(tmp_path, two()[1])

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=1, added=0, updated=0, without_text=0, failed=[])
    assert all_versions(db) == before


@pytest.mark.parametrize("left", [[], [prolongation()]], ids=["all", "one"])
def test_reply_missing_from_its_interpellation_is_deleted(db: Conn, tmp_path: Path, left: list[JSON]) -> None:
    write_two(tmp_path)
    load_interpellations(db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, *left), two()[1])

    result = load_interpellations(db, tmp_path, 10)

    assert result == InterpellationLoad(total=2, added=0, updated=1, without_text=0, failed=[])
    assert replies(db, 7) == [(seq, None, None) for seq in range(len(left))]
    assert replies(db, 8) == [(0, "PDF888", None)]


def test_other_terms_are_never_touched(db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111"), title="Z dziewiątej kadencji"), term=9)
    write_body(tmp_path, 7, "Pytanie z dziewiątej", term=9)
    load_interpellations(db, tmp_path, 9)
    before, before_versions = content(db, 9), all_versions(db, 9)
    write_two(tmp_path)

    result = load_interpellations(db, tmp_path, 10)

    assert (result.added, result.updated) == (2, 0)  # the same number in another term is a new row
    assert (content(db, 9), all_versions(db, 9)) == (before, before_versions)
    assert text(db, 7) == ["Pytanie 7", "Czy?"]


# --- load_cache ---


def write_rest_of_cache(raw_dir: Path) -> None:
    """MPs 23 and 332 and one sitting, as load_cache needs them."""
    term_dir = raw_dir / "term10"
    term_dir.mkdir(parents=True, exist_ok=True)
    mps = [
        {
            "id": mp_id,
            "firstName": "Jan",
            "lastName": "Kowalski",
            "firstLastName": "Jan Kowalski",
            "active": True,
            "club": "KO",
        }
        for mp_id in (23, 332)
    ]
    (term_dir / "MP.json").write_text(json.dumps(mps), encoding="utf-8")
    (term_dir / "proceedings.json").write_text(
        json.dumps([{"number": 69, "title": "69. Posiedzenie Sejmu RP"}]), encoding="utf-8"
    )


@pytest.fixture
def empty_db(empty_database_url: str) -> Iterator[Conn]:
    """Migrated, with no MPs: load_cache has to load them before the interpellations."""
    apply_migrations(empty_database_url, MIGRATIONS_DIR)
    with psycopg.connect(empty_database_url) as conn:
        yield conn


def test_load_cache_loads_the_interpellations(empty_db: Conn, tmp_path: Path) -> None:
    write_rest_of_cache(tmp_path)
    write_two(tmp_path)

    first = load_cache(empty_db, tmp_path, 10)
    second = load_cache(empty_db, tmp_path, 10)

    assert first.interpellations == InterpellationLoad(total=2, added=2, updated=0, without_text=0, failed=[])
    assert second.interpellations == InterpellationLoad(
        total=2, added=0, updated=0, without_text=0, failed=[]
    )
    assert nums(empty_db) == [7, 8]


def test_load_cache_without_the_list_loads_the_rest_with_a_warning(
    empty_db: Conn, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_rest_of_cache(tmp_path)

    with caplog.at_level(logging.WARNING):
        result = load_cache(empty_db, tmp_path, 10)

    assert result.interpellations is None
    assert (result.mps.total, result.sittings) == (2, 1)
    assert any("interpellations" in message for message in warnings_of(caplog))
    assert nums(empty_db) == []


# --- main ---


@pytest.fixture
def cli(tmp_path: Path, empty_database_url: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A committed throw-away database and a raw dir, both given to main() through the environment."""
    apply_migrations(empty_database_url, MIGRATIONS_DIR)
    monkeypatch.setenv("SEJM_DATABASE_URL", empty_database_url)
    monkeypatch.setenv("SEJM_RAW_DIR", str(tmp_path))
    monkeypatch.setenv("SEJM_TERM", "10")
    write_rest_of_cache(tmp_path)
    return tmp_path, empty_database_url


def test_main_prints_the_number_of_interpellations(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_two(raw_dir)
    body_file(raw_dir, 8).unlink()  # not downloaded yet: not a failure

    assert main() == 0

    out = capsys.readouterr().out
    assert re.search(r"\b2 interpellations\b", out), out
    assert "0 skipped" in out
    with psycopg.connect(url) as conn:
        assert nums(conn) == [7, 8]


def test_main_failed_interpellations_count_as_skipped_and_the_rest_is_stored(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    raw_dir, url = cli
    write_two(raw_dir)
    write_list(raw_dir, *two(), interpellation(9, **signed_by("499")))

    assert main() == 1

    out = capsys.readouterr().out
    assert re.search(r"\b2 interpellations\b", out), out
    assert "1 skipped" in out
    with psycopg.connect(url) as conn:
        assert nums(conn) == [7, 8]


def test_main_without_the_list_still_succeeds(
    cli: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main() == 0
    assert "0 interpellations" in capsys.readouterr().out


# --- real data ---


@pytest.mark.slow
def test_cached_interpellations_load_completely_and_twice_the_same() -> None:
    """Whatever `make fetch-interpellations` has downloaded; skipped when data/raw has no list."""
    raw_dir = Path(__file__).parent.parent.parent / "data" / "raw"
    if not (raw_dir / "term10/interpellations.json").exists() or not (raw_dir / "term10/MP.json").exists():
        pytest.skip("no interpellations or MP list in data/raw/term10")
    listed = json.loads((raw_dir / "term10/interpellations.json").read_text(encoding="utf-8"))
    mps: JSON = json.loads((raw_dir / "term10/MP.json").read_text(encoding="utf-8"))

    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        with psycopg.connect(url) as conn:
            load_mps(conn, 10, mps)
            first = load_interpellations(conn, raw_dir, 10)
            second = load_interpellations(conn, raw_dir, 10)
            stored = [len(table) for table in content(conn)]

    assert first.failed == []
    assert (first.total, first.added, first.updated) == (len(listed), len(listed), 0)
    assert stored == [
        len(listed),
        sum(len(e["from"]) for e in listed),
        sum(len(e["replies"]) for e in listed),
    ]
    assert (second.total, second.added, second.updated, second.failed) == (len(listed), 0, 0, [])
    assert second.without_text == first.without_text
