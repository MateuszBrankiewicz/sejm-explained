"""History of changed and deleted rows, written by triggers. Throw-away databases.

Contract under test (migration 004_row_history.sql, sejm.db.interpellations):
- row_history(id, table_name, key, operation, old_row, changed_at): one row per changed or deleted row.
  key: the columns that identify the row, as an object (the primary key; of a reply term, num and key, because
  its seq is only its place in the list and may change); old_row: every column of the row before the change;
  operation: UPDATE or DELETE; changed_at: the time of the transaction
- one trigger function, AFTER UPDATE OR DELETE FOR EACH ROW, on exactly TABLES; the key columns are the
  arguments of the trigger, so the function knows no table by name
- not recorded: an INSERT; an UPDATE that changes nothing; in interpellation and interpellation_reply an
  UPDATE that only fills missing paragraphs (the text was downloaded later). Text that changes, disappears
  or arrives together with another change is recorded. A changed seq alone is not recorded either
- when a key column changes, key and old_row have the old values; rows deleted by a cascade are recorded;
  a rolled back change is not
- the migration applies to a database with rows and records nothing by itself
- loading: the same data again adds nothing; each changed row adds one row. A reply is matched by its key,
  wherever it is in the list; a prolongation, which has no key, by its content, and those left on both sides
  in their order. So DELETE means that the reply is gone from the interpellation; a new one, which moves the
  others, is not recorded
"""

import random
import shutil
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import LiteralString

import psycopg
import pytest
from psycopg import errors, sql

from sejm.db.interpellations import load_interpellations
from sejm.db.load import load_cache, load_clubs, load_mps
from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations
from sejm.db.prints import load_prints
from sejm.jsontypes import JSON

from .conftest import temp_database
from .test_interpellations import (
    body_file,
    insert,
    interpellation,
    prolongation,
    reply,
    seed,
    signed_by,
    write_body,
    write_list,
    write_rest_of_cache,
    write_two,
)
from .test_mps import mp
from .test_prints import print_entry, three_prints

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
Row = tuple[object, ...]
Values = dict[str, object]

TABLES = ("club", "interpellation", "interpellation_reply", "mp", "print")

# One full row of each table, with NULLs, dates, times and arrays where the table has them.
SAMPLES: dict[str, Values] = {
    "club": {"term": 10, "id": "KO", "name": None},
    "mp": {
        "term": 10,
        "id": 5,
        "first_name": "Anna",
        "last_name": "Żółć",
        "full_name": "Anna Żółć",
        "active": True,
        "district_num": 13,
        "district_name": None,
    },
    "print": {
        "term": 10,
        "number": "3138-A",
        "title": 'Projekt "ustawy"',
        "document_date": date(2026, 9, 25),
        "delivery_date": None,
        "change_date": datetime(2026, 10, 1, 10, 52, 2, tzinfo=UTC),
        "process_prints": ["3138", "3139"],
        "associated_prints": [],
    },
    "interpellation": {
        "term": 10,
        "num": 8,
        "title": "Interpelacja w sprawie nr 8",
        "receipt_date": date(2026, 2, 28),
        "sent_date": None,
        "last_modified": datetime(2026, 4, 1, 13, 23, 2, tzinfo=UTC),
        "recipients": ["minister zdrowia", "minister cyfryzacji"],
        "paragraphs": ["Pytanie, 8", 'Czy "tak"?'],
        "source_url": "https://sejm.gov.pl/8",
    },
    "interpellation_reply": {
        "term": 10,
        "num": 7,
        "seq": 0,
        "key": "AAA111",
        "author": "Minister",
        "receipt_date": date(2026, 3, 24),
        "last_modified": datetime(2026, 3, 25, 21, 0, 11, tzinfo=UTC),
        "prolongation": False,
        "only_attachment": False,
        "paragraphs": ["Odpowiedź A", "Z poważaniem"],
        "source_url": None,
    },
}
KEYS: dict[str, Values] = {
    "club": {"term": 10, "id": "KO"},
    "mp": {"term": 10, "id": 5},
    "print": {"term": 10, "number": "3138-A"},
    "interpellation": {"term": 10, "num": 8},
    "interpellation_reply": {"term": 10, "num": 7, "key": "AAA111"},
}
CHANGES: dict[str, Values] = {
    "club": {"name": "Koalicja Obywatelska"},  # from NULL: only missing paragraphs are not recorded
    "mp": {"active": False},
    "print": {"process_prints": ["3138"]},
    "interpellation": {"sent_date": date(2026, 3, 5)},
    "interpellation_reply": {"author": "Wiceminister"},
}
WITH_TEXT = ("interpellation", "interpellation_reply")


def insert_samples(conn: Conn) -> None:
    """The five samples, and interpellation 7 for the reply."""
    insert(conn, "interpellation", SAMPLES["interpellation"] | {"num": 7})
    for table, row in SAMPLES.items():
        insert(conn, table, row)


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[Conn]:
    """The samples; everything is rolled back after the test."""
    with psycopg.connect(database_url) as conn:
        insert_samples(conn)
        yield conn
        conn.rollback()


@pytest.fixture
def load_db(database_url: str) -> Iterator[Conn]:
    """MPs 1, 23 and 332, the authors in the raw cache of test_interpellations; rolled back too."""
    with psycopg.connect(database_url) as conn:
        seed(conn)
        yield conn
        conn.rollback()


# --- changing and reading ---


def assignments(values: Values, separator: LiteralString) -> sql.Composed:
    return sql.SQL(separator).join(
        sql.SQL("{} = {}").format(sql.Identifier(column), sql.Placeholder()) for column in values
    )


def update(conn: Conn, table: str, key: Values, values: Values) -> None:
    query = sql.SQL("UPDATE {} SET {} WHERE {}").format(
        sql.Identifier(table), assignments(values, ", "), assignments(key, " AND ")
    )
    assert conn.execute(query, [*values.values(), *key.values()]).rowcount == 1


def delete(conn: Conn, table: str, key: Values) -> None:
    query = sql.SQL("DELETE FROM {} WHERE {}").format(sql.Identifier(table), assignments(key, " AND "))
    assert conn.execute(query, list(key.values())).rowcount == 1


def history(conn: Conn) -> list[Row]:
    """(table_name, operation, key) in the order of the changes."""
    return conn.execute("SELECT table_name, operation, key FROM row_history ORDER BY id").fetchall()


def old_values(conn: Conn, *columns: str) -> list[Row]:
    """The given columns of each old_row, in the order of the changes."""
    fields = sql.SQL(", ").join(sql.SQL("old_row -> {}").format(sql.Literal(c)) for c in columns)
    return conn.execute(sql.SQL("SELECT {} FROM row_history ORDER BY id").format(fields)).fetchall()


def old_rows(conn: Conn, table: str) -> list[Values]:
    """Each old_row of a table with the types of its columns, so that JSON formats do not matter."""
    cur = conn.execute(
        sql.SQL(
            "SELECT r.* FROM row_history h, jsonb_populate_record(NULL::{}, h.old_row) r"
            " WHERE h.table_name = %s ORDER BY h.id"
        ).format(sql.Identifier(table)),
        (table,),
    )
    assert cur.description is not None
    names = [column.name for column in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


# --- the table ---


def test_migration_is_the_fourth_file(empty_database_url: str) -> None:
    assert apply_migrations(empty_database_url, MIGRATIONS_DIR)[3:4] == ["004_row_history.sql"]


def test_columns_of_the_table(db: Conn) -> None:
    assert db.execute(
        "SELECT column_name, data_type, is_nullable, identity_generation, column_default"
        " FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'row_history'"
        " ORDER BY ordinal_position"
    ).fetchall() == [
        ("id", "bigint", "NO", "ALWAYS", None),
        ("table_name", "text", "NO", None, None),
        ("key", "jsonb", "NO", None, None),
        ("operation", "text", "NO", None, None),
        ("old_row", "jsonb", "NO", None, None),
        ("changed_at", "timestamp with time zone", "NO", None, "now()"),
    ]


def test_primary_key_and_index(db: Conn) -> None:
    found = db.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'row_history'").fetchall()

    definitions = [str(r[0]) for r in found]
    assert any("UNIQUE" in d and d.endswith("(id)") for d in definitions), definitions
    assert any(d.endswith("(table_name, key)") for d in definitions), definitions


def test_operation_is_update_or_delete(db: Conn) -> None:
    add = "INSERT INTO row_history (table_name, key, operation, old_row) VALUES ('mp', '{}', %s, '{}')"
    db.execute(add, ("UPDATE",))
    db.execute(add, ("DELETE",))

    for operation in ("INSERT", "update"):
        with pytest.raises(errors.CheckViolation), db.transaction():
            db.execute(add, (operation,))


# --- the triggers ---


def test_exactly_these_tables_have_the_trigger(db: Conn) -> None:
    found = db.execute(
        "SELECT c.relname, t.tgtype::int, t.tgenabled::text, t.tgnargs > 0"
        " FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid"
        " WHERE NOT t.tgisinternal AND p.prosrc ILIKE '%row_history%' ORDER BY c.relname"
    ).fetchall()

    row, on_delete, on_update = 1, 8, 16  # bits of tgtype; BEFORE, INSERT and TRUNCATE would add others
    assert found == [(table, row | on_delete | on_update, "O", True) for table in TABLES]


def test_all_triggers_use_one_function(db: Conn) -> None:
    found = db.execute(
        "SELECT count(*), count(DISTINCT tgfoid) FROM pg_trigger"
        " WHERE NOT tgisinternal AND tgrelid = ANY(%s::regclass[])",
        (list(TABLES),),
    ).fetchall()

    assert found == [(len(TABLES), 1)]


@pytest.mark.parametrize("table", TABLES)
def test_function_does_not_know_the_tables_by_name(db: Conn, table: str) -> None:
    # The same trigger on a copy with another name and no primary key: the arguments have to be enough.
    [(definition,)] = db.execute(
        "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal AND tgrelid = %s::regclass",
        (table,),
    ).fetchall()
    on_copy = str(definition).replace(f" ON public.{table} ", " ON public.other ")
    assert on_copy != definition
    db.execute(sql.SQL("CREATE TABLE other (LIKE {})").format(sql.Identifier(table)))
    db.execute(on_copy.encode())
    insert(db, "other", SAMPLES[table])

    update(db, "other", KEYS[table], CHANGES[table])

    assert history(db) == [("other", "UPDATE", KEYS[table])]


def test_unknown_key_column_is_an_error(db: Conn) -> None:
    # Otherwise a renamed column would silently give keys like {"num": null}.
    with pytest.raises(errors.RaiseException, match="club"), db.transaction():
        db.execute("ALTER TABLE club RENAME COLUMN id TO code")
        db.execute("UPDATE club SET name = 'Nowa'")


# --- what is recorded ---


@pytest.mark.parametrize("table", TABLES)
def test_update_keeps_the_whole_previous_row(db: Conn, table: str) -> None:
    update(db, table, KEYS[table], CHANGES[table])

    assert history(db) == [(table, "UPDATE", KEYS[table])]
    assert old_rows(db, table) == [SAMPLES[table]]


@pytest.mark.parametrize("table", TABLES)
def test_delete_keeps_the_whole_previous_row(db: Conn, table: str) -> None:
    delete(db, table, KEYS[table])

    assert history(db) == [(table, "DELETE", KEYS[table])]
    assert old_rows(db, table) == [SAMPLES[table]]


@pytest.mark.parametrize("table", TABLES)
def test_old_row_names_every_column(db: Conn, table: str) -> None:
    # Also the empty ones: a column that is left out could not be told from one added later.
    update(db, table, KEYS[table], CHANGES[table])
    delete(db, table, KEYS[table])

    found = db.execute(
        "SELECT ARRAY(SELECT jsonb_object_keys(old_row) ORDER BY 1) FROM row_history ORDER BY id"
    ).fetchall()
    assert found == [(sorted(SAMPLES[table]),)] * 2


def test_old_row_is_plain_json(db: Conn) -> None:
    update(db, "print", KEYS["print"], {"title": "Nowy"})

    assert old_values(
        db, "term", "title", "document_date", "delivery_date", "process_prints", "associated_prints"
    ) == [(10, 'Projekt "ustawy"', "2026-09-25", None, ["3138", "3139"], [])]


@pytest.mark.parametrize("table", TABLES)
def test_changed_key_is_recorded_under_the_old_one(db: Conn, table: str) -> None:
    column, value = list(KEYS[table].items())[-1]
    new_value = "NEW" if isinstance(value, str) else 99

    update(db, table, KEYS[table], {column: new_value})

    assert history(db) == [(table, "UPDATE", KEYS[table])]
    assert old_rows(db, table) == [SAMPLES[table]]


def test_each_change_adds_a_row_with_the_values_before_it(db: Conn) -> None:
    for name in ("Pierwsza", "Druga"):
        update(db, "club", KEYS["club"], {"name": name})
    delete(db, "club", KEYS["club"])

    assert [r[1] for r in history(db)] == ["UPDATE", "UPDATE", "DELETE"]
    assert old_values(db, "name") == [(None,), ("Pierwsza",), ("Druga",)]


def test_one_statement_records_every_row_it_changes(db: Conn) -> None:
    insert(db, "club", {"term": 10, "id": "PiS", "name": "PiS"})
    insert(db, "club", {"term": 9, "id": "KO", "name": "Nowa"})

    db.execute("UPDATE club SET name = 'Nowa'")  # term 9 has this name already

    assert sorted(history(db), key=str) == [
        ("club", "UPDATE", {"term": 10, "id": "KO"}),
        ("club", "UPDATE", {"term": 10, "id": "PiS"}),
    ]


def test_cascade_records_the_replies_too(db: Conn) -> None:
    second = SAMPLES["interpellation_reply"] | {"seq": 1, "key": None, "paragraphs": None}
    insert(db, "interpellation_reply", second)
    insert(db, "interpellation_author", {"term": 10, "num": 7, "mp_id": 5, "position": 0})

    delete(db, "interpellation", {"term": 10, "num": 7})

    assert sorted(history(db), key=str) == [  # nothing about the author
        ("interpellation", "DELETE", {"term": 10, "num": 7}),
        ("interpellation_reply", "DELETE", {"term": 10, "num": 7, "key": "AAA111"}),
        ("interpellation_reply", "DELETE", {"term": 10, "num": 7, "key": None}),
    ]
    replies = sorted(old_rows(db, "interpellation_reply"), key=lambda r: str(r["seq"]))
    assert replies == [SAMPLES["interpellation_reply"], second]


# --- what is not recorded ---


def test_insert_is_not_recorded(db: Conn) -> None:
    assert db.execute("SELECT count(*) FROM mp").fetchone() == (1,)  # the samples were inserted
    assert history(db) == []


@pytest.mark.parametrize("table", TABLES)
def test_update_that_changes_nothing_is_not_recorded(db: Conn, table: str) -> None:
    update(db, table, KEYS[table], SAMPLES[table])

    assert history(db) == []


def test_reply_that_only_moves_in_the_list_is_not_recorded(db: Conn) -> None:
    update(db, "interpellation_reply", KEYS["interpellation_reply"], {"seq": 4})

    assert history(db) == []


def test_reply_that_moves_and_changes_is_recorded_with_its_old_place(db: Conn) -> None:
    update(db, "interpellation_reply", KEYS["interpellation_reply"], {"seq": 4, "author": "Inny"})

    assert history(db) == [("interpellation_reply", "UPDATE", KEYS["interpellation_reply"])]
    assert old_rows(db, "interpellation_reply") == [SAMPLES["interpellation_reply"]]


def test_reply_that_moves_and_gets_its_first_text_is_not_recorded(db: Conn) -> None:
    key = add_without_text(db, "interpellation_reply")

    update(db, "interpellation_reply", key, {"seq": 4, "paragraphs": ["Tekst"]})

    assert history(db) == []


def test_rolled_back_change_is_not_recorded(db: Conn) -> None:
    with db.transaction():
        for table in TABLES:
            update(db, table, KEYS[table], CHANGES[table])
        assert len(history(db)) == len(TABLES)
        raise psycopg.Rollback

    assert history(db) == []


# --- text downloaded later ---


@pytest.mark.parametrize("table", WITH_TEXT)
def test_text_that_only_fills_a_gap_is_not_recorded(db: Conn, table: str) -> None:
    key = add_without_text(db, table)

    update(db, table, key, {"paragraphs": ["Tekst"]})

    assert history(db) == []


def add_without_text(db: Conn, table: str) -> Values:
    """Another row of the table without paragraphs; returns its key."""
    key = KEYS[table] | ({"num": 50} if table == "interpellation" else {"key": "BBB222"})
    place = {"seq": 50} if table == "interpellation_reply" else {}
    insert(db, table, SAMPLES[table] | key | place | {"paragraphs": None})
    return key


@pytest.mark.parametrize("table", WITH_TEXT)
def test_text_that_comes_with_another_change_is_recorded(db: Conn, table: str) -> None:
    key = add_without_text(db, table)

    update(db, table, key, {"paragraphs": ["Tekst"], **CHANGES[table]})

    assert history(db) == [(table, "UPDATE", key)]
    column = next(iter(CHANGES[table]))
    assert old_values(db, "paragraphs", column) == [(None, SAMPLES[table][column])]


OTHER_VALUES: dict[str, Values] = {
    "interpellation": {
        "title": "Inny",
        "receipt_date": date(2026, 1, 1),
        "sent_date": date(2026, 1, 1),
        "last_modified": datetime(2026, 1, 1, tzinfo=UTC),
        "recipients": ["Inny"],
        "source_url": "https://sejm.gov.pl/inny",
    },
    "interpellation_reply": {
        "key": "CCC333",
        "author": "Inny",
        "receipt_date": date(2026, 1, 1),
        "last_modified": datetime(2026, 1, 1, tzinfo=UTC),
        "prolongation": True,
        "only_attachment": True,
        "source_url": "https://sejm.gov.pl/inny",
    },
}


@pytest.mark.parametrize(
    ("table", "column"), [(table, column) for table, values in OTHER_VALUES.items() for column in values]
)
def test_no_other_column_can_change_unnoticed_with_the_text(db: Conn, table: str, column: str) -> None:
    assert OTHER_VALUES[table].keys() == SAMPLES[table].keys() - {"term", "num", "seq", "paragraphs"}
    key = add_without_text(db, table)

    update(db, table, key, {"paragraphs": ["Tekst"], column: OTHER_VALUES[table][column]})

    assert history(db) == [(table, "UPDATE", key)]


@pytest.mark.parametrize("table", WITH_TEXT)
def test_other_change_of_a_row_without_text_is_recorded(db: Conn, table: str) -> None:
    key = add_without_text(db, table)

    update(db, table, key, CHANGES[table])

    assert history(db) == [(table, "UPDATE", key)]


@pytest.mark.parametrize("new", [["Po korekcie"], None], ids=["changed", "removed"])
@pytest.mark.parametrize("table", WITH_TEXT)
def test_text_that_changes_or_disappears_is_recorded(db: Conn, table: str, new: list[str] | None) -> None:
    update(db, table, KEYS[table], {"paragraphs": new})

    assert history(db) == [(table, "UPDATE", KEYS[table])]
    assert old_values(db, "paragraphs") == [(SAMPLES[table]["paragraphs"],)]


# --- databases with committed rows ---


def test_changed_at_is_the_time_of_the_transaction(empty_database_url: str) -> None:
    apply_migrations(empty_database_url, MIGRATIONS_DIR)
    times: list[object] = []
    with psycopg.connect(empty_database_url, autocommit=True) as conn:
        insert_samples(conn)
        for name in ("Pierwsza", "Druga"):
            with conn.transaction():
                times += [r[0] for r in conn.execute("SELECT now()")]
                update(conn, "club", KEYS["club"], {"name": name})

        stored = conn.execute("SELECT changed_at FROM row_history ORDER BY id").fetchall()

    assert [r[0] for r in stored] == times
    assert times[0] != times[1]


def test_migration_applies_to_a_database_with_rows(empty_database_url: str, tmp_path: Path) -> None:
    for path in MIGRATIONS_DIR.glob("00[123]_*.sql"):
        shutil.copy(path, tmp_path)
    assert len(apply_migrations(empty_database_url, tmp_path)) == 3
    with psycopg.connect(empty_database_url) as conn:
        insert_samples(conn)

    assert apply_migrations(empty_database_url, MIGRATIONS_DIR)[:1] == ["004_row_history.sql"]

    with psycopg.connect(empty_database_url) as conn:
        assert history(conn) == []
        for table in TABLES:  # rows older than the migration have a history from now on
            update(conn, table, KEYS[table], CHANGES[table])
            assert old_rows(conn, table) == [SAMPLES[table]]
        assert len(history(conn)) == len(TABLES)


# --- loading MPs, clubs and prints ---


def test_changed_mp_adds_one_row(load_db: Conn) -> None:
    load_mps(load_db, 10, [mp(5), mp(6)])
    load_mps(load_db, 10, [mp(5), mp(6)])
    assert history(load_db) == []

    load_mps(load_db, 10, [mp(5), mp(6, active=False), mp(7)])

    assert history(load_db) == [("mp", "UPDATE", {"term": 10, "id": 6})]
    assert old_values(load_db, "active", "full_name") == [(True, "Imię6 Nazwisko6")]


def test_changed_club_name_adds_one_row(load_db: Conn) -> None:
    before: list[JSON] = [{"id": "KO", "name": "Koalicja"}, {"id": "PiS", "name": "PiS"}]
    load_clubs(load_db, 10, before)
    load_clubs(load_db, 10, before)
    assert history(load_db) == []

    load_clubs(load_db, 10, [{"id": "KO", "name": "Koalicja Obywatelska"}, before[1]])

    assert history(load_db) == [("club", "UPDATE", {"term": 10, "id": "KO"})]
    assert old_values(load_db, "name") == [("Koalicja",)]


def test_changed_print_adds_one_row(load_db: Conn) -> None:
    load_prints(load_db, 10, three_prints())
    load_prints(load_db, 10, three_prints())
    assert history(load_db) == []

    load_prints(load_db, 10, [three_prints()[0], print_entry("3329", "Nowy tytuł", processPrint=["3329"])])

    assert history(load_db) == [("print", "UPDATE", {"term": 10, "number": "3329"})]
    assert old_values(load_db, "title", "process_prints") == [("Poselski projekt ustawy", ["3329"])]


# --- loading interpellations ---


def test_same_interpellations_again_add_nothing(load_db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)

    load_interpellations(load_db, tmp_path, 10)
    load_interpellations(load_db, tmp_path, 10)

    assert history(load_db) == []


def test_bodies_downloaded_later_add_nothing(load_db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    for path in (body_file(tmp_path, 7), body_file(tmp_path, 7, "AAA111"), body_file(tmp_path, 8)):
        path.unlink()
    load_interpellations(load_db, tmp_path, 10)
    write_two(tmp_path)

    assert load_interpellations(load_db, tmp_path, 10).updated == 2

    assert history(load_db) == []


def test_changed_interpellation_adds_one_row(load_db: Conn, tmp_path: Path) -> None:
    replies = [reply("AAA111"), prolongation()]
    write_list(tmp_path, interpellation(7, *replies), interpellation(8))
    write_body(tmp_path, 7, "Pytanie 7")
    load_interpellations(load_db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, *replies, title="Nowy tytuł"), interpellation(8))

    load_interpellations(load_db, tmp_path, 10)

    assert history(load_db) == [("interpellation", "UPDATE", {"term": 10, "num": 7})]
    assert old_values(load_db, "title", "paragraphs") == [("Interpelacja w sprawie nr 7", ["Pytanie 7"])]


def test_corrected_texts_add_one_row_each(load_db: Conn, tmp_path: Path) -> None:
    write_two(tmp_path)
    load_interpellations(load_db, tmp_path, 10)
    write_body(tmp_path, 7, "Pytanie po korekcie")
    write_body(tmp_path, 7, "Odpowiedź po korekcie", key="AAA111")

    load_interpellations(load_db, tmp_path, 10)

    assert sorted(history(load_db), key=str) == [
        ("interpellation", "UPDATE", {"term": 10, "num": 7}),
        ("interpellation_reply", "UPDATE", {"term": 10, "num": 7, "key": "AAA111"}),
    ]
    assert [r["paragraphs"] for r in old_rows(load_db, "interpellation")] == [["Pytanie 7", "Czy?"]]
    assert [r["paragraphs"] for r in old_rows(load_db, "interpellation_reply")] == [["Odpowiedź A"]]


def test_changed_authors_add_nothing(load_db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111")))
    load_interpellations(load_db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, reply("AAA111"), **signed_by("001")))

    assert load_interpellations(load_db, tmp_path, 10).updated == 1

    assert history(load_db) == []


@pytest.mark.parametrize(
    ("after", "recorded"),
    [
        (
            [reply("AAA111"), reply("BBB222", **{"from": "Inny"}), prolongation()],
            [("UPDATE", 1, "BBB222")],
        ),
        ([reply("AAA111"), reply("BBB222"), prolongation("2026-03-21")], [("UPDATE", 2, None)]),
        ([reply("AAA111"), reply("BBB222"), prolongation(), reply("CCC333")], []),
        ([reply("AAA111"), reply("BBB222")], [("DELETE", 2, None)]),
        ([reply("AAA111"), reply("CCC333"), prolongation()], [("DELETE", 1, "BBB222")]),
        ([reply("AAA111"), reply("BBB222"), reply("CCC333")], [("DELETE", 2, None)]),
        ([reply("AAA111"), prolongation(), prolongation()], [("DELETE", 1, "BBB222")]),
        ([reply("BBB222"), reply("AAA111"), prolongation()], []),
        ([reply("CCC333"), reply("AAA111"), reply("BBB222"), prolongation()], []),
        (
            [reply("CCC333"), reply("AAA111"), reply("BBB222", **{"from": "Inny"}), prolongation()],
            [("UPDATE", 1, "BBB222")],
        ),
        (
            [reply("AAA111"), reply("BBB222"), reply("CCC333"), prolongation("2026-03-21")],
            [("UPDATE", 2, None)],
        ),
        ([reply("AAA111"), reply("BBB222"), prolongation("2026-03-21"), prolongation()], []),
        ([prolongation(), reply("BBB222")], [("DELETE", 0, "AAA111")]),
        ([reply("BBB222"), prolongation()], [("DELETE", 0, "AAA111")]),
        ([], [("DELETE", 0, "AAA111"), ("DELETE", 1, "BBB222"), ("DELETE", 2, None)]),
    ],
    ids=[
        "changed",
        "prolongation changed",
        "added at the end",
        "last removed",
        "another reply",
        "answer after a prolongation",
        "prolongation after an answer",
        "swapped",
        "shifted by a new one",
        "shifted and changed",
        "prolongation shifted and changed",
        "second prolongation before the first",
        "first removed and the others swapped",
        "first removed",
        "all removed",
    ],
)
def test_only_removed_and_changed_replies_are_recorded(
    load_db: Conn, tmp_path: Path, after: list[JSON], recorded: list[Row]
) -> None:
    write_body(tmp_path, 7, "Odpowiedź A", key="AAA111")
    write_body(tmp_path, 7, "Odpowiedź B", key="BBB222")
    write_list(tmp_path, interpellation(7, reply("AAA111"), reply("BBB222"), prolongation()))
    load_interpellations(load_db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, *after))

    load_interpellations(load_db, tmp_path, 10)

    found = load_db.execute(
        "SELECT table_name, key, operation, old_row -> 'seq', old_row -> 'key', old_row -> 'paragraphs'"
        " FROM row_history ORDER BY old_row -> 'seq'"
    ).fetchall()
    texts: dict[object, object] = {"AAA111": ["Odpowiedź A"], "BBB222": ["Odpowiedź B"], None: None}
    assert found == [
        ("interpellation_reply", {"term": 10, "num": 7, "key": key}, operation, seq, key, texts[key])
        for operation, seq, key in recorded
    ]


def test_shifted_reply_with_its_first_text_adds_nothing(load_db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111"), prolongation()))
    load_interpellations(load_db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, reply("BBB222"), reply("AAA111"), prolongation()))
    write_body(tmp_path, 7, "Odpowiedź A", key="AAA111")

    load_interpellations(load_db, tmp_path, 10)

    assert history(load_db) == []


def test_reply_moved_to_another_interpellation_is_recorded(load_db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111")), interpellation(8))
    load_interpellations(load_db, tmp_path, 10)
    write_list(tmp_path, interpellation(7), interpellation(8, reply("AAA111")))

    load_interpellations(load_db, tmp_path, 10)

    assert history(load_db) == [("interpellation_reply", "DELETE", {"term": 10, "num": 7, "key": "AAA111"})]


def expected_history(num: int, before: list[dict[str, JSON]], after: list[dict[str, JSON]]) -> list[Row]:
    """(num, operation, key, author, receipt_date) of the replies that changed or are gone."""

    def recorded(operation: str, old: dict[str, JSON]) -> Row:
        return (num, operation, old.get("key"), old["from"], old["receiptDate"])

    listed = {r["key"]: r for r in after if "key" in r}
    found = [
        recorded("UPDATE" if r["key"] in listed else "DELETE", r)
        for r in before
        if "key" in r and listed.get(r["key"]) != r
    ]
    left = [r for r in after if "key" not in r]
    gone: list[dict[str, JSON]] = []
    for old in (r for r in before if "key" not in r):
        if old in left:
            left.remove(old)
        else:
            gone.append(old)
    return found + [recorded("UPDATE" if i < len(left) else "DELETE", old) for i, old in enumerate(gone)]


def test_random_changes_of_the_lists(load_db: Conn, tmp_path: Path) -> None:
    # Replies move, change, go and pass to the other interpellation, all at once: no old place or key may
    # block a new one, and nothing is recorded except what changed or is gone.
    rng = random.Random(7)
    before: dict[int, list[dict[str, JSON]]] = {7: [], 8: []}
    for _ in range(100):
        answers = [reply(f"KEY{i}", **{"from": rng.choice(["A", "A", "B"])}) for i in range(6)]
        pool = answers + [prolongation(f"2026-03-0{i}") for i in (1, 1, 2, 3, 4)]
        chosen = rng.sample(pool, rng.randrange(len(pool) + 1))
        middle = rng.randrange(len(chosen) + 1)
        after = {7: chosen[:middle], 8: chosen[middle:]}
        write_list(tmp_path, *(interpellation(num, *listed) for num, listed in after.items()))
        load_db.execute("DELETE FROM row_history")

        load_interpellations(load_db, tmp_path, 10)

        stored = load_db.execute(
            "SELECT num, seq, key, author, receipt_date::text FROM interpellation_reply ORDER BY num, seq"
        ).fetchall()
        assert stored == [
            (num, seq, r.get("key"), r["from"], r["receiptDate"])
            for num, listed in after.items()
            for seq, r in enumerate(listed)
        ]
        found = load_db.execute(
            "SELECT old_row -> 'num', operation, old_row -> 'key', old_row -> 'author',"
            " old_row -> 'receipt_date' FROM row_history"
        ).fetchall()
        expected = [row for num in after for row in expected_history(num, before[num], after[num])]
        assert sorted(found, key=str) == sorted(expected, key=str)
        before = after


def test_reply_changed_together_with_its_first_text_adds_one_row(load_db: Conn, tmp_path: Path) -> None:
    write_list(tmp_path, interpellation(7, reply("AAA111")))
    load_interpellations(load_db, tmp_path, 10)
    write_list(tmp_path, interpellation(7, reply("AAA111", **{"from": "Inny"})))
    write_body(tmp_path, 7, "Odpowiedź A", key="AAA111")

    load_interpellations(load_db, tmp_path, 10)

    assert history(load_db) == [("interpellation_reply", "UPDATE", {"term": 10, "num": 7, "key": "AAA111"})]
    assert old_values(load_db, "author", "paragraphs") == [("Minister Jan Nowak", None)]


# --- the whole cache ---


def test_same_cache_twice_adds_nothing(empty_database_url: str, tmp_path: Path) -> None:
    apply_migrations(empty_database_url, MIGRATIONS_DIR)
    write_rest_of_cache(tmp_path)
    write_two(tmp_path)
    (tmp_path / "term10/clubs.json").write_text('[{"id": "KO", "name": "Koalicja"}]', encoding="utf-8")
    (tmp_path / "term10/prints.json").write_text(
        '[{"number": "3138", "title": "Projekt", "changeDate": "2026-10-01T12:52:02"}]', encoding="utf-8"
    )
    with psycopg.connect(empty_database_url) as conn:
        for _ in range(2):
            load_cache(conn, tmp_path, 10)

        for table in TABLES:
            assert conn.execute(sql.SQL("SELECT 1 FROM {}").format(sql.Identifier(table))).fetchone()
        assert history(conn) == []
