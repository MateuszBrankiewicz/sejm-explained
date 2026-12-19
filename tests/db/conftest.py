"""Throw-away databases for tests, so tests never touch the `sejm` database. Needs `make db-up`."""

import contextlib
import uuid
from collections.abc import Generator, Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from sejm.config import Settings


@contextlib.contextmanager
def temp_database() -> Generator[str]:
    """URL of a new empty database, dropped on exit."""
    admin_url = Settings().database_url
    name = f"sejm_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_conninfo(admin_url, dbname=name)
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def empty_database_url() -> Iterator[str]:
    """A fresh empty database for each test (migration runner tests)."""
    with temp_database() as url:
        yield url
