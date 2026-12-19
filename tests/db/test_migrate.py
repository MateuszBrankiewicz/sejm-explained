"""Migration runner: numbered plain SQL files applied once, in order, each in its own transaction.

Contract under test (sejm.db.migrate):
- apply_migrations(database_url, directory=MIGRATIONS_DIR) -> list[str]: names of the files applied now
- migration files are NNN_name.sql, applied in name order; other files in the directory are ignored
- applied files are recorded in schema_migrations(name, checksum, applied_at)
- a second run applies nothing (the ingest and `make migrate` can always call it)
- a failing migration is rolled back as a whole and not recorded; earlier ones stay applied
- an applied migration whose file changed since -> MigrationError (fix with a new migration instead)
- a recorded migration whose file is gone -> MigrationError (database newer than the code)
- MIGRATIONS_DIR (src/sejm/db/migrations) applies cleanly to an empty database
"""

from pathlib import Path

import psycopg
import pytest

from sejm.db.migrate import MIGRATIONS_DIR, MigrationError, apply_migrations

pytestmark = pytest.mark.db


def write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8")


def tables(database_url: str) -> set[str]:
    with psycopg.connect(database_url) as conn:
        rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
    return {str(r[0]) for r in rows}


def test_applies_files_in_name_order_and_records_them(empty_database_url: str, tmp_path: Path) -> None:
    write(tmp_path, "002_b.sql", "CREATE TABLE b (a_id int REFERENCES a);")  # needs 001 first
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int PRIMARY KEY);")
    write(tmp_path, "README.md", "not a migration")

    assert apply_migrations(empty_database_url, tmp_path) == ["001_a.sql", "002_b.sql"]
    assert {"a", "b", "schema_migrations"} <= tables(empty_database_url)
    with psycopg.connect(empty_database_url) as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM schema_migrations ORDER BY name")]
    assert names == ["001_a.sql", "002_b.sql"]


def test_second_run_applies_nothing(empty_database_url: str, tmp_path: Path) -> None:
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int);")
    apply_migrations(empty_database_url, tmp_path)

    assert apply_migrations(empty_database_url, tmp_path) == []


def test_new_file_is_applied_on_the_next_run(empty_database_url: str, tmp_path: Path) -> None:
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int);")
    apply_migrations(empty_database_url, tmp_path)
    write(tmp_path, "002_b.sql", "CREATE TABLE b (id int);")

    assert apply_migrations(empty_database_url, tmp_path) == ["002_b.sql"]


def test_failing_migration_is_rolled_back_as_a_whole(empty_database_url: str, tmp_path: Path) -> None:
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int);")
    write(tmp_path, "002_bad.sql", "CREATE TABLE b (id int);\nSELECT no_such_function();")

    with pytest.raises(psycopg.Error):
        apply_migrations(empty_database_url, tmp_path)

    assert "a" in tables(empty_database_url)
    assert "b" not in tables(empty_database_url)  # first statement of the failed file rolled back too
    write(tmp_path, "002_bad.sql", "CREATE TABLE b (id int);")  # fixed file: applied next time
    assert apply_migrations(empty_database_url, tmp_path) == ["002_bad.sql"]


def test_changed_applied_migration_is_an_error(empty_database_url: str, tmp_path: Path) -> None:
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int);")
    apply_migrations(empty_database_url, tmp_path)
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id bigint);")

    with pytest.raises(MigrationError, match=r"001_a\.sql"):
        apply_migrations(empty_database_url, tmp_path)


def test_recorded_migration_missing_from_disk_is_an_error(empty_database_url: str, tmp_path: Path) -> None:
    write(tmp_path, "001_a.sql", "CREATE TABLE a (id int);")
    apply_migrations(empty_database_url, tmp_path)
    (tmp_path / "001_a.sql").unlink()

    with pytest.raises(MigrationError, match=r"001_a\.sql"):
        apply_migrations(empty_database_url, tmp_path)


def test_project_migrations_apply_to_an_empty_database(empty_database_url: str) -> None:
    applied = apply_migrations(empty_database_url, MIGRATIONS_DIR)

    assert applied
    assert applied[0].startswith("001_")
    assert apply_migrations(empty_database_url, MIGRATIONS_DIR) == []
