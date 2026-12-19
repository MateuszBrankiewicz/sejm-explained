"""Schema rules the database itself enforces (migrations in src/sejm/db/migrations).

Requirements from the roadmap (M1, first tests) and docs/decyzje.md (2026-12-19, database schema):
- print key is (term, number): the same number in two terms is two prints
- club on the statement day: an MP who changed clubs has the old club on old statements
  (view statement_club, from mp_club_membership periods; periods of one MP never overlap)
- keys come from the API, so a repeated ingest can upsert (INSERT ... ON CONFLICT)
- memberID 0 in the API (minister, guest) is stored as mp_id NULL, never 0
- re-ingesting a statement replaces its segments: deleting a statement deletes its segments
"""

from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from psycopg import errors

from sejm.db.migrate import MIGRATIONS_DIR, apply_migrations

from .conftest import temp_database

pytestmark = pytest.mark.db


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with temp_database() as url:
        apply_migrations(url, MIGRATIONS_DIR)
        yield url


@pytest.fixture
def db(database_url: str) -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    """Connection inside a transaction that is rolled back after the test: tests do not see each other."""
    with psycopg.connect(database_url) as conn:
        seed(conn)
        yield conn
        conn.rollback()


def seed(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    conn.execute("INSERT INTO club (term, id, name) VALUES (10, 'A', 'Klub A'), (10, 'B', 'Klub B')")
    conn.execute(
        "INSERT INTO mp (term, id, first_name, last_name, full_name, active)"
        " VALUES (10, 1, 'Jan', 'Kowalski', 'Jan Kowalski', true)"
    )
    conn.execute("INSERT INTO sitting (term, number, title) VALUES (10, 69, '69. Posiedzenie Sejmu RP')")
    conn.execute(
        "INSERT INTO sitting_day (term, sitting, day, day_number)"
        " VALUES (10, 69, '2024-06-05', 1), (10, 69, '2025-06-05', 2)"
    )


def add_statement(
    conn: psycopg.Connection[tuple[object, ...]], day: str, num: int, mp_id: int | None
) -> None:
    conn.execute(
        "INSERT INTO statement (term, sitting, day, num, speaker_label, mp_id, source_url)"
        " VALUES (10, 69, %s, %s, 'Poseł Jan Kowalski', %s, 'https://api.sejm.gov.pl/...')",
        (day, num, mp_id),
    )


def club_of(conn: psycopg.Connection[tuple[object, ...]], day: str, num: int) -> object:
    row = conn.execute(
        "SELECT club_id FROM statement_club WHERE term = 10 AND sitting = 69 AND day = %s AND num = %s",
        (day, num),
    ).fetchone()
    assert row is not None, "statement missing from statement_club"
    return row[0]


# --- prints ---


def test_same_print_number_in_two_terms_is_two_prints(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("INSERT INTO print (term, number, title) VALUES (9, '123', 'Druk z 9. kadencji')")
    db.execute("INSERT INTO print (term, number, title) VALUES (10, '123', 'Druk z 10. kadencji')")

    row = db.execute("SELECT title FROM print WHERE term = 10 AND number = '123'").fetchone()
    assert row == ("Druk z 10. kadencji",)


def test_print_number_is_unique_within_a_term(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("INSERT INTO print (term, number, title) VALUES (10, '123', 'Pierwszy')")

    with pytest.raises(errors.UniqueViolation), db.transaction():
        db.execute("INSERT INTO print (term, number, title) VALUES (10, '123', 'Drugi')")


# --- club on the statement day ---


def test_mp_who_changed_club_keeps_the_old_club_on_old_statements(
    db: psycopg.Connection[tuple[object, ...]],
) -> None:
    db.execute(
        "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source) VALUES"
        " (10, 1, 'A', '[2023-11-13, 2025-03-01)', 'votes'),"
        " (10, 1, 'B', '[2025-03-01,)', 'snapshot')"
    )
    add_statement(db, "2024-06-05", 10, mp_id=1)
    add_statement(db, "2025-06-05", 10, mp_id=1)

    assert club_of(db, "2024-06-05", 10) == "A"
    assert club_of(db, "2025-06-05", 10) == "B"


def test_club_change_day_belongs_to_the_new_club(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute(
        "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source) VALUES"
        " (10, 1, 'A', '[2023-11-13, 2025-06-05)', 'votes'),"
        " (10, 1, 'B', '[2025-06-05,)', 'votes')"
    )
    add_statement(db, "2025-06-05", 10, mp_id=1)

    assert club_of(db, "2025-06-05", 10) == "B"


def test_overlapping_club_periods_of_one_mp_are_rejected(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute(
        "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source)"
        " VALUES (10, 1, 'A', '[2023-11-13, 2025-03-01)', 'votes')"
    )

    with pytest.raises(errors.ExclusionViolation), db.transaction():
        db.execute(
            "INSERT INTO mp_club_membership (term, mp_id, club_id, during, source)"
            " VALUES (10, 1, 'B', '[2025-01-01,)', 'snapshot')"
        )


def test_statement_without_mp_or_membership_has_no_club(db: psycopg.Connection[tuple[object, ...]]) -> None:
    add_statement(db, "2024-06-05", 3, mp_id=None)  # minister: memberID 0 in the API
    add_statement(db, "2024-06-05", 4, mp_id=1)  # MP with no known club on that day

    assert club_of(db, "2024-06-05", 3) is None
    assert club_of(db, "2024-06-05", 4) is None


# --- statements ---


def test_member_id_zero_is_not_an_mp(db: psycopg.Connection[tuple[object, ...]]) -> None:
    with pytest.raises(errors.CheckViolation), db.transaction():
        add_statement(db, "2024-06-05", 3, mp_id=0)


def test_statement_needs_a_known_sitting_day(db: psycopg.Connection[tuple[object, ...]]) -> None:
    with pytest.raises(errors.ForeignKeyViolation), db.transaction():
        add_statement(db, "2024-06-06", 1, mp_id=None)


def test_statement_cannot_end_before_it_starts(db: psycopg.Connection[tuple[object, ...]]) -> None:
    with pytest.raises(errors.CheckViolation), db.transaction():
        db.execute(
            "INSERT INTO statement (term, sitting, day, num, speaker_label, source_url, started_at, ended_at)"
            " VALUES (10, 69, '2024-06-05', 1, 'Poseł X', 'u',"
            " '2024-06-05 10:00+02', '2024-06-05 09:00+02')"
        )


def test_deleting_a_statement_deletes_its_segments(db: psycopg.Connection[tuple[object, ...]]) -> None:
    add_statement(db, "2024-06-05", 1, mp_id=1)
    db.execute(
        "INSERT INTO statement_segment (term, sitting, day, num, seq, speaker_label, paragraphs) VALUES"
        " (10, 69, '2024-06-05', 1, 0, 'Poseł Jan Kowalski', ARRAY['Wysoka Izbo!']),"
        " (10, 69, '2024-06-05', 1, 1, 'Wicemarszałek', ARRAY['Dziękuję.'])"
    )

    db.execute(
        "DELETE FROM statement WHERE term = 10 AND sitting = 69 AND day = %s AND num = 1", (date(2024, 6, 5),)
    )

    row = db.execute("SELECT count(*) FROM statement_segment").fetchone()
    assert row == (0,)


# --- votings ---


def test_mp_votes_once_per_voting_and_the_vote_keeps_its_club(
    db: psycopg.Connection[tuple[object, ...]],
) -> None:
    db.execute(
        "INSERT INTO voting (term, sitting, voting_number, voted_at, title, kind)"
        " VALUES (10, 69, 1, '2024-06-05 11:00+02', 'Głosowanie nad całością projektu', 'ELECTRONIC')"
    )
    db.execute(
        "INSERT INTO vote (term, sitting, voting_number, mp_id, club_id, vote)"
        " VALUES (10, 69, 1, 1, 'A', 'YES')"
    )

    with pytest.raises(errors.UniqueViolation), db.transaction():
        db.execute(
            "INSERT INTO vote (term, sitting, voting_number, mp_id, club_id, vote)"
            " VALUES (10, 69, 1, 1, 'B', 'NO')"
        )
    row = db.execute(
        "SELECT club_id FROM vote WHERE term = 10 AND sitting = 69 AND voting_number = 1"
    ).fetchone()
    assert row == ("A",)
