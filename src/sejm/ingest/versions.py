"""Dated, gzipped versions of API lists that change over time (MP, clubs, prints).

The contract is defined by tests/ingest/test_versions.py.
"""

import gzip
import json
import logging
import re
import zlib
from datetime import date
from pathlib import Path

from sejm.ingest.client import write_atomic
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)

_VERSION_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json\.gz$")
_READ_ERRORS = (OSError, EOFError, zlib.error, ValueError)


def save_version(raw_dir: Path, term: int, name: str, data: JSON, today: date) -> bool:
    """Save a gzipped dated copy when data differs from the newest version; True if written."""
    directory = _version_dir(raw_dir, term, name)
    newest = _newest_version(directory)
    if newest is not None:
        try:
            existing = _read_gzip_json(newest)
        except _READ_ERRORS:
            pass  # unreadable newest version counts as different
        else:
            if existing == data:
                return False

    payload = gzip.compress(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    write_atomic(directory / f"{today.isoformat()}.json.gz", payload)
    return True


def read_versions(raw_dir: Path, term: int, name: str) -> list[tuple[date, JSON]]:
    """Read every valid version of a list in date order; bad names or corrupt files are warned and skipped."""
    directory = _version_dir(raw_dir, term, name)
    if not directory.is_dir():
        return []

    versions: list[tuple[date, JSON]] = []
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        day = _parse_version_date(path.name)
        if day is None:
            log.warning("term %d, versions/%s: skipping badly named file %s", term, name, path.name)
            continue
        try:
            data = _read_gzip_json(path)
        except _READ_ERRORS as e:
            log.warning("term %d, versions/%s: skipping unreadable file %s (%s)", term, name, path.name, e)
            continue
        versions.append((day, data))
    versions.sort(key=lambda pair: pair[0])
    return versions


def _version_dir(raw_dir: Path, term: int, name: str) -> Path:
    return raw_dir / f"term{term}/versions/{name}"


def _parse_version_date(filename: str) -> date | None:
    match = _VERSION_FILE.fullmatch(filename)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _newest_version(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    dated = [
        (day, path)
        for path in directory.iterdir()
        if path.is_file() and (day := _parse_version_date(path.name)) is not None
    ]
    return max(dated, key=lambda pair: pair[0])[1] if dated else None


def _read_gzip_json(path: Path) -> JSON:
    data: JSON = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
    return data
