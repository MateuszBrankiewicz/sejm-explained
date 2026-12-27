"""Download one sitting, prints, MPs and clubs, interpellations, or the whole term into the raw cache.

The contract is defined by tests/ingest/test_fetch.py, test_fetch_term.py, test_prints.py and test_mps.py.
Run: python -m sejm.ingest.fetch SITTING | --prints | --mps | --interpellations | --all
"""

import argparse
import logging
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from sejm.config import Settings
from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.interpellations import fetch_interpellations
from sejm.ingest.mps import fetch_mps
from sejm.ingest.prints import fetch_prints
from sejm.ingest.proceedings import SittingDay, days_to_fetch, transcripts_published
from sejm.ingest.votings import VotingsFetch, fetch_votings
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
    ours = [p for p in _proceedings(client, term) if isinstance(p, dict) and p.get("number") == proceeding]
    if not ours:
        raise ValueError(f"sitting {proceeding} is not in the term {term} proceedings list")
    return _fetch_days(client, proceeding, days_to_fetch(term, ours, today))


def fetch_term(client: SejmClient, term: int, today: date) -> Iterator[tuple[SittingFetch, VotingsFetch]]:
    """Download every past sitting with its votings, newest first; yields each sitting when it is done."""
    by_sitting: dict[int, list[SittingDay]] = {}
    for day in days_to_fetch(term, _proceedings(client, term), today):
        by_sitting.setdefault(day.proceeding, []).append(day)
    for sitting in sorted(by_sitting, reverse=True):
        transcripts = _fetch_days(client, sitting, by_sitting[sitting])
        try:
            votings = fetch_votings(client, term, sitting)
        except ApiError as e:
            log.warning("%s", e)
            votings = VotingsFetch(sitting=sitting, votings=0, failed=[f"term{term}/votings/{sitting}"])
        yield transcripts, votings


def _proceedings(client: SejmClient, term: int) -> list[JSON]:
    """The list of all sittings of the term, always fresh."""
    proceedings = client.get_json(f"term{term}/proceedings", refresh=True)
    if not isinstance(proceedings, list):
        raise ApiError(f"term{term}/proceedings: expected a list, got {type(proceedings).__name__}")
    return proceedings


def _fetch_days(client: SejmClient, proceeding: int, sitting_days: list[SittingDay]) -> SittingFetch:
    days: list[date] = []
    not_published: list[date] = []
    failed: list[str] = []
    statements = 0
    for day in sitting_days:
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
        description="Download transcripts, votings, prints, MPs and interpellations into the raw cache."
    )
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("sitting", type=int, nargs="?", help="sitting (proceeding) number, e.g. 69")
    what.add_argument(
        "--all", action="store_true", help="prints, MPs/clubs and every past sitting, newest first"
    )
    what.add_argument("--prints", action="store_true", help="the prints list of the term")
    what.add_argument("--mps", action="store_true", help="the MPs and clubs lists of the term")
    what.add_argument(
        "--interpellations", action="store_true", help="interpellations list and HTML bodies of the term"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    settings = Settings()
    try:
        client = SejmClient.from_settings(settings)
    except ValueError as e:  # e.g. no contact address
        print(f"error: {e}", file=sys.stderr)
        return 1
    with client:
        if args.all:
            failed = _run_term(client, settings.term)
        elif args.prints:
            failed = _run_prints(client, settings.term, date.today())
        elif args.mps:
            failed = _run_mps(client, settings.term, date.today())
        elif args.interpellations:
            failed = _run_interpellations(client, settings.term)
        else:
            failed = _run_sitting(client, settings.term, args.sitting)

    for path in failed:
        print(f"  failed: {path}")
    return 1 if failed else 0


def _run_prints(client: SejmClient, term: int, today: date) -> list[str]:
    try:
        count = fetch_prints(client, term, today)
    except ApiError as e:
        print(f"error (prints): {e}", file=sys.stderr)
        return [f"term{term}/prints"]
    print(f"prints: {count}", flush=True)
    return []


def _run_mps(client: SejmClient, term: int, today: date) -> list[str]:
    try:
        result = fetch_mps(client, term, today)
    except ApiError as e:
        print(f"error (MPs): {e}", file=sys.stderr)
        return [f"term{term}/MP"]
    version = ", new version" if result.snapshot_saved else ""
    print(f"MPs: {result.mps}, clubs: {result.clubs}{version}", flush=True)
    return result.failed


def _run_interpellations(client: SejmClient, term: int) -> list[str]:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        result = fetch_interpellations(client, term)
    except ApiError as e:
        print(f"error (interpellations): {e}", file=sys.stderr)
        return [f"term{term}/interpellations"]
    print(
        f"interpellations: {result.listed}, {result.bodies} bodies, "
        f"{result.replies} replies, {len(result.failed)} failed",
        flush=True,
    )
    return result.failed


def _run_term(client: SejmClient, term: int) -> list[str]:
    logging.getLogger("httpx").setLevel(logging.WARNING)  # tens of thousands of requests: no line for each
    today = date.today()
    failed = _run_prints(client, term, today)
    failed += _run_mps(client, term, today)
    try:
        for transcripts, votings in fetch_term(client, term, today):
            _print_transcripts(transcripts)
            _print_votings(votings)
            failed += transcripts.failed + votings.failed
    except ApiError as e:  # only the proceedings list: nothing was downloaded
        print(f"error: {e}", file=sys.stderr)
        failed.append(f"term{term}/proceedings")
    return failed


def _run_sitting(client: SejmClient, term: int, sitting: int) -> list[str]:
    # Independent: an outage of the proceedings list must not stop the votings, and the reverse.
    failed: list[str] = []
    try:
        transcripts = fetch_sitting(client, term, sitting, date.today())
        _print_transcripts(transcripts)
        failed += transcripts.failed
    except (ApiError, ValueError) as e:  # no traceback for an API outage or a wrong sitting number
        print(f"error (transcripts): {e}", file=sys.stderr)
        failed.append("transcripts")
    try:
        votings = fetch_votings(client, term, sitting)
        _print_votings(votings)
        failed += votings.failed
    except ApiError as e:
        print(f"error (votings): {e}", file=sys.stderr)
        failed.append("votings")
    return failed


def _print_transcripts(result: SittingFetch) -> None:
    print(
        f"sitting {result.proceeding}: {len(result.days)} days, {result.statements} statements, "
        f"{len(result.not_published)} days not published, {len(result.failed)} failed",
        flush=True,
    )


def _print_votings(result: VotingsFetch) -> None:
    print(f"sitting {result.sitting}: {result.votings} votings, {len(result.failed)} failed", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
