"""Dated, compressed copies of the lists that change over time (MP, clubs, prints).

Contract under test (sejm.ingest.versions):
- save_version(raw_dir, term, name, data, today) -> bool: keeps the whole answer as
  <raw_dir>/term{term}/versions/{name}/{YYYY-MM-DD}.json.gz when it differs from the newest version, or
  when there is none; True when a file was written
    - compared as parsed JSON: another key order or other whitespace is not a change
    - only the newest version counts, so going back to an older content is a change
    - the same day again: the file of that day is overwritten
    - a newest version that cannot be read counts as different; a file with another name is not a version
    - atomic: a temporary file + rename, so a failed write leaves the old files as they were
- read_versions(raw_dir, term, name) -> [(date, data)], sorted by date; a badly named or unreadable file is
  skipped with a warning; no directory gives []
"""

import gzip
import json
import logging
import os
from datetime import date
from pathlib import Path

import pytest

from sejm.ingest.versions import read_versions, save_version
from sejm.jsontypes import JSON

DAY_1 = date(2026, 12, 19)
DAY_2 = date(2026, 12, 20)
DAY_3 = date(2027, 1, 3)
OLD: JSON = [{"id": 1, "club": "KO", "name": "Wałęsa"}]
NEW: JSON = [{"id": 1, "club": "PiS", "name": "Wałęsa"}]

GOOD_GZIP = gzip.compress(json.dumps(OLD).encode())
CORRUPT = {
    "empty file": b"",
    "not gzip": b'[{"id": 1}]',
    "cut short": GOOD_GZIP[:-12],
    "damaged inside": GOOD_GZIP[:10] + b"\xff" * 8 + GOOD_GZIP[18:],
    "not JSON": gzip.compress(b'[{"id": 1'),
    "not UTF-8": gzip.compress(b'["\xff\xfe"]'),
}
corrupt_files = pytest.mark.parametrize("content", CORRUPT.values(), ids=CORRUPT.keys())


def version_file(raw_dir: Path, day: str, name: str = "MP", term: int = 10) -> Path:
    return raw_dir / f"term{term}/versions/{name}/{day}.json.gz"


def write_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def unpacked(path: Path) -> JSON:
    data: JSON = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
    return data


def files(raw_dir: Path) -> dict[str, bytes]:
    """Every file under raw_dir, temporary ones too."""
    return {p.relative_to(raw_dir).as_posix(): p.read_bytes() for p in raw_dir.rglob("*") if p.is_file()}


# --- save_version ---


def test_first_call_writes_a_compressed_dated_copy(tmp_path: Path) -> None:
    assert save_version(tmp_path, 10, "MP", OLD, DAY_1) is True

    assert list(files(tmp_path)) == ["term10/versions/MP/2026-12-19.json.gz"]
    assert unpacked(version_file(tmp_path, "2026-12-19")) == OLD


def test_changed_content_is_a_new_version_and_the_old_one_stays(tmp_path: Path) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    before = version_file(tmp_path, "2026-12-19").read_bytes()

    assert save_version(tmp_path, 10, "MP", NEW, DAY_2) is True

    assert version_file(tmp_path, "2026-12-19").read_bytes() == before
    assert unpacked(version_file(tmp_path, "2026-12-20")) == NEW


@pytest.mark.parametrize("day", [DAY_1, DAY_2], ids=["same day", "next day"])
def test_equal_content_writes_nothing(tmp_path: Path, day: date) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    before, mtime = files(tmp_path), version_file(tmp_path, "2026-12-19").stat().st_mtime_ns

    assert save_version(tmp_path, 10, "MP", OLD, day) is False

    assert files(tmp_path) == before
    assert version_file(tmp_path, "2026-12-19").stat().st_mtime_ns == mtime


def test_other_key_order_and_whitespace_are_not_a_change(tmp_path: Path) -> None:
    text = '[ {"name": "Wa\\u0142\\u0119sa",\n   "club": "KO",   "id": 1} ]\n'
    write_file(version_file(tmp_path, "2026-12-19"), gzip.compress(text.encode()))
    before = files(tmp_path)

    assert save_version(tmp_path, 10, "MP", OLD, DAY_2) is False

    assert files(tmp_path) == before


def test_change_on_the_same_day_overwrites_the_file_of_that_day(tmp_path: Path) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)

    assert save_version(tmp_path, 10, "MP", NEW, DAY_1) is True

    assert list(files(tmp_path)) == ["term10/versions/MP/2026-12-19.json.gz"]
    assert unpacked(version_file(tmp_path, "2026-12-19")) == NEW


def test_going_back_to_an_older_content_is_a_change(tmp_path: Path) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    save_version(tmp_path, 10, "MP", NEW, DAY_2)

    assert save_version(tmp_path, 10, "MP", OLD, DAY_3) is True

    assert read_versions(tmp_path, 10, "MP") == [(DAY_1, OLD), (DAY_2, NEW), (DAY_3, OLD)]


@corrupt_files
def test_corrupt_newest_version_counts_as_different(tmp_path: Path, content: bytes) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    write_file(version_file(tmp_path, "2026-12-20"), content)

    assert save_version(tmp_path, 10, "MP", OLD, DAY_3) is True

    assert unpacked(version_file(tmp_path, "2027-01-03")) == OLD


def test_corrupt_version_of_today_is_replaced(tmp_path: Path) -> None:
    write_file(version_file(tmp_path, "2026-12-19"), CORRUPT["cut short"])

    assert save_version(tmp_path, 10, "MP", OLD, DAY_1) is True

    assert read_versions(tmp_path, 10, "MP") == [(DAY_1, OLD)]


def test_badly_named_file_is_not_the_newest_version(tmp_path: Path) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    write_file(version_file(tmp_path, "latest"), gzip.compress(json.dumps(NEW).encode()))
    before = files(tmp_path)

    assert save_version(tmp_path, 10, "MP", OLD, DAY_2) is False
    assert files(tmp_path) == before


def test_names_and_terms_are_kept_apart(tmp_path: Path) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)

    assert save_version(tmp_path, 10, "clubs", OLD, DAY_1) is True
    assert save_version(tmp_path, 9, "MP", OLD, DAY_1) is True

    assert version_file(tmp_path, "2026-12-19", "clubs").is_file()
    assert version_file(tmp_path, "2026-12-19", term=9).is_file()


@pytest.mark.parametrize("day", [DAY_1, DAY_2], ids=["overwriting", "new file"])
def test_failed_write_leaves_the_old_files_and_no_half_written_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: date
) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    before = files(tmp_path)

    def broken_rename(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    # Whichever is used to put the finished file in place (Path.replace and Path.rename call these too).
    monkeypatch.setattr(os, "replace", broken_rename)
    monkeypatch.setattr(os, "rename", broken_rename)

    with pytest.raises(OSError, match="disk full"):
        save_version(tmp_path, 10, "MP", NEW, day)

    assert files(tmp_path) == before  # the temporary file is cleaned up as well


# --- read_versions ---


def test_versions_are_read_in_date_order(tmp_path: Path) -> None:
    for day, data in ((DAY_3, OLD), (DAY_1, OLD), (DAY_2, NEW)):
        write_file(version_file(tmp_path, day.isoformat()), gzip.compress(json.dumps(data).encode()))

    assert read_versions(tmp_path, 10, "MP") == [(DAY_1, OLD), (DAY_2, NEW), (DAY_3, OLD)]


def test_no_versions_yet(tmp_path: Path) -> None:
    assert read_versions(tmp_path, 10, "MP") == []


@corrupt_files
def test_unreadable_version_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: bytes
) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    save_version(tmp_path, 10, "MP", NEW, DAY_3)
    write_file(version_file(tmp_path, "2026-12-20"), content)

    with caplog.at_level(logging.WARNING):
        assert read_versions(tmp_path, 10, "MP") == [(DAY_1, OLD), (DAY_3, NEW)]

    assert "2026-12-20" in caplog.text


@pytest.mark.parametrize("name", ["latest", "2026-13-40"])
def test_badly_named_version_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    save_version(tmp_path, 10, "MP", OLD, DAY_1)
    write_file(version_file(tmp_path, name), gzip.compress(json.dumps(NEW).encode()))

    with caplog.at_level(logging.WARNING):
        assert read_versions(tmp_path, 10, "MP") == [(DAY_1, OLD)]

    assert name in caplog.text
