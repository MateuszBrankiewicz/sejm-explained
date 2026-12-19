"""Plain SQL migrations: numbered files applied once, in order, each in its own transaction.

The contract is defined by tests/db/test_migrate.py. Run: python -m sejm.db.migrate (make migrate).
"""

import hashlib
import re
import sys
from pathlib import Path

import psycopg

from sejm.config import Settings

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_NAME = re.compile(r"\d{3}_[a-z0-9_]+\.sql")
# Two runs at once (e.g. cron + manual) wait for each other instead of applying a file twice.
_LOCK = "SELECT pg_advisory_lock(hashtext('sejm.migrations'))"
_UNLOCK = "SELECT pg_advisory_unlock(hashtext('sejm.migrations'))"


class MigrationError(RuntimeError):
    """Migrations on disk and in the database disagree; needs a human, not a retry."""


def apply_migrations(database_url: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply the files not applied yet; return their names."""
    files = {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if _NAME.fullmatch(p.name)}
    applied: list[str] = []
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.execute(_LOCK)
        try:
            recorded = {
                str(name): str(checksum)
                for name, checksum in conn.execute("SELECT name, checksum FROM schema_migrations")
            }
            _check_recorded(recorded, files)
            for name in sorted(files.keys() - recorded.keys()):
                with conn.transaction():
                    conn.execute(files[name])  # bytes: a file of several statements, no parameters
                    conn.execute(
                        "INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)",
                        (name, _checksum(files[name])),
                    )
                applied.append(name)
        finally:
            conn.execute(_UNLOCK)
    return applied


def _check_recorded(recorded: dict[str, str], files: dict[str, bytes]) -> None:
    for name, checksum in sorted(recorded.items()):
        if name not in files:
            raise MigrationError(f"{name} is applied in the database but missing on disk")
        if _checksum(files[name]) != checksum:
            raise MigrationError(f"{name} changed after it was applied: add a new migration instead")


def _checksum(text: bytes) -> str:
    return hashlib.sha256(text).hexdigest()


def main() -> int:
    try:
        applied = apply_migrations(Settings().database_url)
    except (MigrationError, psycopg.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print("applied: " + ", ".join(applied) if applied else "database is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
