"""Download one whole sitting (transcript lists + statement HTML) into the raw cache.

The contract is defined by tests/ingest/test_fetch.py. Run: python -m sejm.ingest.fetch SITTING
"""

import argparse
import logging
import sys
from dataclasses import dataclass
from datetime import date

from sejm.config import Settings
from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.proceedings import SittingDay, days_to_fetch, transcripts_published
from sejm.ingest.votings import fetch_votings
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SittingFetch:
    proceeding: int
    days: list[date]
    not_published: list[date]
    statements: int
    failed: list[str]


def fetch_sitting(client: SejmClient, term: int, proceeding: int, today: date) -> SittingFetch:
    """Download every published day of one sitting; failures are recorded, not raised (except the list)."""
    proceedings = client.get_json(f"term{term}/proceedings", refresh=True)
    if not isinstance(proceedings, list):
        raise ApiError(f"term{term}/proceedings: expected a list, got {type(proceedings).__name__}")
    ours = [p for p in proceedings if isinstance(p, dict) and p.get("number") == proceeding]
    if not ours:
        raise ValueError(f"sitting {proceeding} is not in the term {term} proceedings list")

    days: list[date] = []
    not_published: list[date] = []
    failed: list[str] = []
    statements = 0
    for day in days_to_fetch(term, ours, today):
        path = day.transcripts_path
        try:
            listing = client.get_json(path, refresh=day.refresh, keep=transcripts_published)
        except ApiError as e:
            log.warning("%s", e)
            failed.append(path)
            continue
        if not transcripts_published(listing):
            not_published.append(day.day)
            continue

        days.append(day.day)
        for num in _statement_nums(listing, day):
            try:
                client.get_html(f"{path}/{num}")
            except ApiError as e:
                log.warning("%s", e)
                failed.append(f"{path}/{num}")
                continue
            statements += 1
    return SittingFetch(proceeding, days, not_published, statements, failed)


def _statement_nums(listing: JSON, day: SittingDay) -> list[int]:
    """Statement numbers from a published list; malformed entries are skipped with a warning."""
    assert isinstance(listing, dict)  # transcripts_published checked the shape
    entries = listing.get("statements")
    assert isinstance(entries, list)
    nums: list[int] = []
    for entry in entries:
        num = entry.get("num") if isinstance(entry, dict) else None
        if isinstance(num, int) and not isinstance(num, bool) and num >= 0:
            nums.append(num)
        else:
            log.warning(
                "sitting %d, %s: skipping malformed statement entry %r", day.proceeding, day.day, entry
            )
    return nums


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download one sitting (transcripts and votings) into the raw cache."
    )
    parser.add_argument("sitting", type=int, help="sitting (proceeding) number, e.g. 69")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    settings = Settings()
    failed: list[str] = []
    with SejmClient.from_settings(settings) as client:
        # Independent: an outage of the proceedings list must not stop the votings, and the reverse.
        try:
            result = fetch_sitting(client, settings.term, args.sitting, date.today())
            print(
                f"sitting {result.proceeding}: {len(result.days)} days, {result.statements} statements, "
                f"{len(result.not_published)} days not published, {len(result.failed)} failed"
            )
            failed += result.failed
        except (ApiError, ValueError) as e:  # no traceback for an API outage or a wrong sitting number
            print(f"error (transcripts): {e}", file=sys.stderr)
            failed.append("transcripts")
        try:
            votings = fetch_votings(client, settings.term, args.sitting)
            print(f"sitting {votings.sitting}: {votings.votings} votings, {len(votings.failed)} failed")
            failed += votings.failed
        except ApiError as e:
            print(f"error (votings): {e}", file=sys.stderr)
            failed.append("votings")

    for path in failed:
        print(f"  failed: {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
