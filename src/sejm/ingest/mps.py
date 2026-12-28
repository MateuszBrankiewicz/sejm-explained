"""MPs and clubs of a term into the raw cache, with dated versions on change.

The contract is defined by tests/ingest/test_mps.py.
"""

import logging
from dataclasses import dataclass
from datetime import date

from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.versions import save_version
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MpsFetch:
    mps: int
    clubs: int
    snapshot_saved: bool
    failed: list[str]


def fetch_mps(client: SejmClient, term: int, today: date) -> MpsFetch:
    """Download term{term}/MP and term{term}/clubs (always fresh) and version changes."""
    mp_path = f"term{term}/MP"
    mps_accepted = snapshot_saved = False

    # The version is saved before the list itself: after an interruption in between, the next run would
    # give the change a later date.
    def keep_mps(data: JSON) -> bool:
        nonlocal mps_accepted, snapshot_saved
        mps_accepted = _valid_mps(data)
        if mps_accepted:
            snapshot_saved = save_version(client.raw_dir, term, "MP", data, today)
        return mps_accepted

    mps_data = client.get_json(mp_path, refresh=True, keep=keep_mps)
    if not mps_accepted or not isinstance(mps_data, list):
        raise ApiError(f"{mp_path}: invalid MP list")

    clubs_path = f"term{term}/clubs"
    clubs_accepted = False

    def keep_clubs(data: JSON) -> bool:
        nonlocal clubs_accepted
        clubs_accepted = _valid_clubs(data)
        if clubs_accepted:
            save_version(client.raw_dir, term, "clubs", data, today)
        return clubs_accepted

    failed: list[str] = []
    clubs_count = 0
    try:
        clubs_data = client.get_json(clubs_path, refresh=True, keep=keep_clubs)
    except ApiError as e:
        log.warning("%s", e)
        failed.append(clubs_path)
    else:
        if not clubs_accepted or not isinstance(clubs_data, list):
            log.warning("%s: invalid clubs list", clubs_path)
            failed.append(clubs_path)
        else:
            clubs_count = len(clubs_data)

    return MpsFetch(mps=len(mps_data), clubs=clubs_count, snapshot_saved=snapshot_saved, failed=failed)


def _valid_mps(data: JSON) -> bool:
    if not isinstance(data, list) or not data:
        return False
    for entry in data:
        if not isinstance(entry, dict):
            return False
        mp_id = entry.get("id")
        active = entry.get("active")
        club = entry.get("club")
        if (
            not isinstance(mp_id, int)
            or isinstance(mp_id, bool)
            or mp_id <= 0
            or not isinstance(active, bool)
            or not isinstance(club, str)
            or not club
        ):
            return False
    return True


def _valid_clubs(data: JSON) -> bool:
    if not isinstance(data, list) or not data:
        return False
    for entry in data:
        if not isinstance(entry, dict):
            return False
        club_id = entry.get("id")
        name = entry.get("name")
        if not isinstance(club_id, str) or not club_id or not isinstance(name, str) or not name:
            return False
    return True
