"""Interpellations: download, the command line option, and the parser of bodies.

Contract under test (sejm.ingest.interpellations, sejm.ingest.fetch):
- fetch_interpellations(client, term) -> InterpellationsFetch(listed, bodies, replies, failed)
    - the list with SejmClient.get_list, always fresh, saved as term{term}/interpellations.json; an
      ApiError on it propagates (nothing can be done without it)
    - question body: only when the entry has a rel="body" link; term{term}/interpellations/{num}/body.html,
      downloaded once and never refreshed
    - reply body: only with a key, prolongation false and onlyAttachment false;
      term{term}/interpellations/{num}/reply/{key}/body.html, downloaded again when the reply's
      lastModified (no zone: Warsaw time) is newer than the mtime of the cached file
    - newest interpellation first, each one with its replies before the next
    - a page without the right heading (parse_body fails) is an ApiError and is not saved; such a file already
      in the cache counts as missing
    - ApiError on one body: its API path goes to `failed` and the rest is still downloaded
    - malformed entries and replies are skipped with a warning
    - listed: entries of the list; bodies and replies: in the cache after the run, downloaded now or before
- python -m sejm.ingest.fetch --interpellations: exclusive with SITTING, --all and --prints; prints
  "interpellations: <listed>" and the failed paths; exit code 1 when anything failed. --all leaves the
  interpellations out (tens of thousands of requests); make fetch-interpellations runs the option
- parse_body(html, *, num) -> list[str]: paragraphs of a question or a reply in document order
    - p, li, table row and br end a paragraph; empty ones are left out
    - ol items start with their number ("1. "; `start` and `value` count), ul items with "- "; the marker
      belongs to the first paragraph of the item
    - cells of a table row are joined with " | "; an empty cell keeps its place, so columns stay in step
    - header paragraphs (int-recipient, int-title, intAuthor, intDateTresc, intDate) and the attachments
      section are dropped; other classes, e.g. "right", are content
    - whitespace, entities, sup and sub as in sejm.ingest.statements
    - no <h1> or another number in it: InterpellationParseError
Expected paragraphs of the real bodies: tests/fixtures/interpellations/*.json, checked by hand.
"""

import json
import logging
import os
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from sejm.ingest import fetch
from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.interpellations import (
    InterpellationParseError,
    InterpellationsFetch,
    fetch_interpellations,
    parse_body,
)
from sejm.jsontypes import JSON

from .test_fetch import FakeApi, make_client
from .test_fetch_term import PRINTS, two_sittings

FIXTURES = Path(__file__).parent.parent / "fixtures" / "interpellations"
LIST = "term10/interpellations"
API_LIST = f"https://api.sejm.gov.pl/sejm/{LIST}"


# --- a fake API with a paged list ---


class InterpellationsApi(FakeApi):
    """FakeApi whose interpellations list is paged and has X-Total-Count, as get_list needs."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        entries = self.answers.get(LIST)
        if request.url.path != f"/sejm/{LIST}" or not isinstance(entries, list):
            return super().__call__(request)
        self.requested.append(LIST)
        offset, limit = (int(request.url.params.get(k, d)) for k, d in (("offset", "0"), ("limit", "50")))
        return httpx.Response(
            200, json=entries[offset : offset + limit], headers={"X-Total-Count": str(len(entries))}
        )

    def bodies_requested(self) -> list[str]:
        return [p for p in self.requested if p != LIST]


def link(rel: str, href: str) -> JSON:
    return {"rel": rel, "href": href}


def interpellation(num: int, *replies: JSON, body: bool = True, **fields: JSON) -> dict[str, JSON]:
    links = [link("web-description", f"https://sejm.gov.pl/sejm10.nsf/interpelacja.xsp?typ=int&nr={num}")]
    if body:
        links.append(link("web-body", f"https://sejm.gov.pl/sejm10.nsf/interpelacjaTresc.xsp?key=K{num}"))
        links.append(link("body", f"{API_LIST}/{num}/body"))
    return {
        "num": num,
        "term": 10,
        "title": f"Interpelacja w sprawie nr {num}",
        "receiptDate": "2024-06-03",
        "sentDate": "2024-06-10",
        "lastModified": "2024-07-01T12:00:00",
        "from": ["023"],
        "to": ["minister zdrowia"],
        "links": links,
        "replies": list(replies),
        **fields,
    }


def reply(key: str, **fields: JSON) -> dict[str, JSON]:
    return {
        "key": key,
        "from": "Sekretarz stanu Jan Kowalski",
        "receiptDate": "2024-07-01",
        "lastModified": "2024-07-01T12:00:00",
        "prolongation": False,
        "onlyAttachment": False,
        "links": [link("web-body", f"https://sejm.gov.pl/sejm10.nsf/interpelacjaTresc.xsp?key={key}")],
        **fields,
    }


def prolongation() -> dict[str, JSON]:
    answer = reply("X", prolongation=True, links=[])
    del answer["key"]
    return answer


def question(num: int, text: str) -> str:
    return f"<h1>Interpelacja nr {num}</h1><p>{text}</p>"


def answer(num: int, text: str) -> str:
    return f"<h1>Odpowiedź na interpelację nr {num}</h1><p>{text}</p>"


def body_path(num: int) -> str:
    return f"{LIST}/{num}/body"


def reply_path(num: int, key: str) -> str:
    return f"{LIST}/{num}/reply/{key}/body"


def three() -> dict[str, JSON | int]:
    """1 with two answers, 2 with none yet, 3 with one."""
    return {
        LIST: [
            interpellation(1, reply("AAA111"), reply("BBB222")),
            interpellation(2),
            interpellation(3, reply("CCC333")),
        ],
        body_path(1): question(1, "pytanie 1"),
        body_path(2): question(2, "pytanie 2"),
        body_path(3): question(3, "pytanie 3"),
        reply_path(1, "AAA111"): answer(1, "odpowiedź A"),
        reply_path(1, "BBB222"): answer(1, "odpowiedź B"),
        reply_path(3, "CCC333"): answer(3, "odpowiedź C"),
    }


def cached_html(raw_dir: Path, path: str) -> str:
    return (raw_dir / f"{path}.html").read_text(encoding="utf-8")


def html_files(raw_dir: Path) -> list[str]:
    return sorted(str(p.relative_to(raw_dir)).removesuffix(".html") for p in raw_dir.rglob("*.html"))


def set_mtime(raw_dir: Path, path: str, at: datetime) -> None:
    os.utime(raw_dir / f"{path}.html", (at.timestamp(), at.timestamp()))


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# --- fetch_interpellations ---


def test_list_and_bodies_land_in_the_cache(tmp_path: Path) -> None:
    result = fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)

    assert result == InterpellationsFetch(listed=3, bodies=3, replies=3, failed=[])
    assert json.loads((tmp_path / f"{LIST}.json").read_text("utf-8")) == three()[LIST]
    assert cached_html(tmp_path, body_path(2)) == question(2, "pytanie 2")
    assert cached_html(tmp_path, reply_path(1, "BBB222")) == answer(1, "odpowiedź B")
    assert html_files(tmp_path) == sorted(str(p) for p in three() if p != LIST)


def test_another_term_uses_that_terms_paths(tmp_path: Path) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path.endswith("/interpellations"):
            return httpx.Response(200, json=[interpellation(7)], headers={"X-Total-Count": "1"})
        return httpx.Response(200, text=question(7, "pytanie"))

    client = SejmClient(
        "https://api.test/sejm", tmp_path, transport=httpx.MockTransport(handler), min_interval_s=0.0
    )

    assert fetch_interpellations(client, 9).bodies == 1

    assert requested == ["/sejm/term9/interpellations", "/sejm/term9/interpellations/7/body"]
    assert (tmp_path / "term9/interpellations/7/body.html").is_file()
    assert not (tmp_path / "term10").exists()


def test_newest_interpellation_first_with_its_replies(tmp_path: Path) -> None:
    api = InterpellationsApi(three())
    fetch_interpellations(make_client(tmp_path, api), 10)

    assert api.requested[0] == LIST
    nums = [int(p.split("/")[2]) for p in api.bodies_requested()]
    assert nums == [3, 3, 2, 1, 1, 1]


def test_question_without_a_body_link_is_not_requested_but_its_reply_is(tmp_path: Path) -> None:
    # 11282: sent and answered, but the question has no body.
    answers = three()
    answers[LIST] = [interpellation(1, reply("AAA111"), body=False), interpellation(2, body=False)]
    api = InterpellationsApi(answers)

    result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert result == InterpellationsFetch(listed=2, bodies=0, replies=1, failed=[])
    assert api.bodies_requested() == [reply_path(1, "AAA111")]


def test_body_link_listed_twice_is_one_request(tmp_path: Path) -> None:
    # 10342 lists web-body and body twice.
    entry = interpellation(2)
    links = entry["links"]
    assert isinstance(links, list)
    links += links[1:]
    api = InterpellationsApi({LIST: [entry], body_path(2): question(2, "pytanie 2")})

    result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert result == InterpellationsFetch(listed=1, bodies=1, replies=0, failed=[])
    assert api.bodies_requested() == [body_path(2)]


@pytest.mark.parametrize(
    "without_html",
    [prolongation(), reply("DDD444", prolongation=True), reply("DDD444", onlyAttachment=True)],
    ids=["prolongation without a key", "prolongation with a key", "only a PDF"],
)
def test_reply_without_html_text_is_not_requested(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, without_html: JSON
) -> None:
    answers = three()
    answers[LIST] = [interpellation(1, without_html, reply("AAA111"))]
    api = InterpellationsApi(answers)

    with caplog.at_level(logging.WARNING):
        result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert result == InterpellationsFetch(listed=1, bodies=1, replies=1, failed=[])
    assert sorted(api.bodies_requested()) == [body_path(1), reply_path(1, "AAA111")]
    assert warnings_of(caplog) == []  # a normal entry, thousands of them


# --- what is downloaded again ---


def test_second_run_only_asks_for_the_list(tmp_path: Path) -> None:
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)
    api = InterpellationsApi(three())

    result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert api.requested == [LIST]
    assert result == InterpellationsFetch(listed=3, bodies=3, replies=3, failed=[])


def test_question_body_is_never_refreshed(tmp_path: Path) -> None:
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)
    set_mtime(tmp_path, body_path(2), datetime(2020, 1, 1, tzinfo=UTC))  # older than lastModified
    api = InterpellationsApi(three())

    fetch_interpellations(make_client(tmp_path, api), 10)

    assert body_path(2) not in api.requested


@pytest.fixture
def far_from_warsaw(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The computer's own time zone must not matter."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.usefixtures("far_from_warsaw")
@pytest.mark.parametrize(
    ("last_modified", "downloaded_at", "again"),
    [
        # Summer: 12:00 in Warsaw is 10:00 UTC. Read as UTC it would be newer than a file from 11:00 UTC.
        ("2024-07-01T12:00:00", datetime(2024, 7, 1, 11, 0, tzinfo=UTC), False),
        ("2024-07-01T12:00:00", datetime(2024, 7, 1, 10, 0, 5, tzinfo=UTC), False),
        ("2024-07-01T12:00:00", datetime(2024, 7, 1, 9, 59, 55, tzinfo=UTC), True),
        # Winter: 12:00 in Warsaw is 11:00 UTC.
        ("2024-01-15T12:00:00", datetime(2024, 1, 15, 11, 30, tzinfo=UTC), False),
        ("2024-01-15T12:00:00", datetime(2024, 1, 15, 10, 30, tzinfo=UTC), True),
    ],
)
def test_reply_is_downloaded_again_only_when_modified_since(
    tmp_path: Path, last_modified: str, downloaded_at: datetime, again: bool
) -> None:
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)
    set_mtime(tmp_path, reply_path(3, "CCC333"), downloaded_at)
    answers = three()
    answers[LIST] = [
        interpellation(1, reply("AAA111"), reply("BBB222")),
        interpellation(3, reply("CCC333", lastModified=last_modified)),
    ]
    answers[reply_path(3, "CCC333")] = answer(3, "odpowiedź po korekcie")
    api = InterpellationsApi(answers)

    result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert api.bodies_requested() == ([reply_path(3, "CCC333")] if again else [])
    expected = answer(3, "odpowiedź po korekcie") if again else answer(3, "odpowiedź C")
    assert cached_html(tmp_path, reply_path(3, "CCC333")) == expected
    assert result.replies == 3


def test_failed_refresh_keeps_the_old_reply(tmp_path: Path) -> None:
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)
    set_mtime(tmp_path, reply_path(3, "CCC333"), datetime(2024, 1, 1, tzinfo=UTC))
    answers = three()
    answers[reply_path(3, "CCC333")] = 503

    result = fetch_interpellations(make_client(tmp_path, InterpellationsApi(answers)), 10)

    # still available in the cache, and reported so that the run ends with exit code 1
    assert result == InterpellationsFetch(listed=3, bodies=3, replies=3, failed=[reply_path(3, "CCC333")])
    assert cached_html(tmp_path, reply_path(3, "CCC333")) == answer(3, "odpowiedź C")


# --- failures and malformed data ---


MAINTENANCE = "<html><h1>Przerwa techniczna</h1></html>"


@pytest.mark.parametrize(
    "page", [MAINTENANCE, "", question(20, "inna")], ids=["other page", "empty", "other number"]
)
def test_page_that_is_not_the_body_is_a_failure_and_is_asked_for_again(tmp_path: Path, page: str) -> None:
    # Status 200, but not the text: saved once, it would never be replaced.
    broken = {body_path(2): page, reply_path(3, "CCC333"): page}
    client = make_client(tmp_path, InterpellationsApi({**three(), **broken}))

    result = fetch_interpellations(client, 10)

    failed = [reply_path(3, "CCC333"), body_path(2)]
    assert result == InterpellationsFetch(listed=3, bodies=2, replies=2, failed=failed)
    assert not set(failed) & set(html_files(tmp_path))

    api = InterpellationsApi(three())
    assert fetch_interpellations(make_client(tmp_path, api), 10).failed == []
    assert api.bodies_requested() == failed


def test_wrong_page_does_not_replace_a_good_reply(tmp_path: Path) -> None:
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)
    set_mtime(tmp_path, reply_path(3, "CCC333"), datetime(2024, 1, 1, tzinfo=UTC))
    answers = {**three(), reply_path(3, "CCC333"): MAINTENANCE}

    result = fetch_interpellations(make_client(tmp_path, InterpellationsApi(answers)), 10)

    assert result == InterpellationsFetch(listed=3, bodies=3, replies=3, failed=[reply_path(3, "CCC333")])
    assert cached_html(tmp_path, reply_path(3, "CCC333")) == answer(3, "odpowiedź C")


def test_wrong_page_already_in_the_cache_counts_as_missing(tmp_path: Path) -> None:
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)
    broken = [reply_path(3, "CCC333"), body_path(2)]
    for path in broken:
        (tmp_path / f"{path}.html").write_text(MAINTENANCE, encoding="utf-8")

    down = InterpellationsApi({**three(), **dict.fromkeys(broken, 503)})
    assert fetch_interpellations(make_client(tmp_path, down), 10) == InterpellationsFetch(
        listed=3, bodies=2, replies=2, failed=broken
    )
    api = InterpellationsApi(three())
    assert fetch_interpellations(make_client(tmp_path, api), 10).failed == []
    assert api.bodies_requested() == broken


@pytest.mark.parametrize("status", [404, 503])
def test_failed_bodies_are_recorded_and_the_rest_is_downloaded(tmp_path: Path, status: int) -> None:
    answers = three()
    answers[body_path(3)] = status
    answers[reply_path(1, "AAA111")] = status

    result = fetch_interpellations(make_client(tmp_path, InterpellationsApi(answers)), 10)

    assert result == InterpellationsFetch(
        listed=3, bodies=2, replies=2, failed=[body_path(3), reply_path(1, "AAA111")]
    )
    assert html_files(tmp_path) == sorted(
        [body_path(1), body_path(2), reply_path(1, "BBB222"), reply_path(3, "CCC333")]
    )


def test_rerun_asks_only_for_what_is_missing(tmp_path: Path) -> None:
    answers = three()
    answers[body_path(1)] = 503
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(answers)), 10)
    api = InterpellationsApi(three())

    result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert api.requested == [LIST, body_path(1)]
    assert result.failed == []


def test_failing_list_propagates_and_keeps_the_cached_one(tmp_path: Path) -> None:
    fetch_interpellations(make_client(tmp_path, InterpellationsApi(three())), 10)
    api = InterpellationsApi({**three(), LIST: 503})

    with pytest.raises(ApiError):
        fetch_interpellations(make_client(tmp_path, api), 10)

    assert api.requested == [LIST]
    assert json.loads((tmp_path / f"{LIST}.json").read_text("utf-8")) == three()[LIST]


@pytest.mark.parametrize(
    "malformed",
    [
        "?",
        None,
        {"title": "bez numeru"},
        {**interpellation(4), "num": "4"},
        {**interpellation(1), "num": True},
    ],
    ids=["text", "null", "no num", "text num", "bool num"],
)
def test_malformed_entry_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, malformed: JSON
) -> None:
    answers = three()
    entries = answers[LIST]
    assert isinstance(entries, list)
    entries.insert(1, malformed)
    api = InterpellationsApi(answers)

    with caplog.at_level(logging.WARNING):
        result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert (result.bodies, result.replies, result.failed) == (3, 3, [])
    assert sorted(api.bodies_requested()) == sorted(str(p) for p in three() if p != LIST)
    assert warnings_of(caplog)


@pytest.mark.parametrize(
    "malformed",
    [
        "?",
        None,
        {**reply("AAA111"), "key": 5},
        {**reply("AAA111"), "key": "../../secret"},
        {**reply("AAA111"), "key": "A?b=1"},
    ],
    ids=["text", "null", "number as key", "path as key", "query as key"],
)
def test_malformed_reply_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, malformed: JSON
) -> None:
    answers = three()
    answers[LIST] = [interpellation(1, malformed, reply("BBB222")), interpellation(2)]
    api = InterpellationsApi(answers)

    with caplog.at_level(logging.WARNING):
        result = fetch_interpellations(make_client(tmp_path, api), 10)

    assert (result.bodies, result.replies, result.failed) == (2, 1, [])
    assert sorted(api.bodies_requested()) == [body_path(1), reply_path(1, "BBB222"), body_path(2)]
    assert warnings_of(caplog)


# --- command line ---


def run_main(
    raw_dir: Path, monkeypatch: pytest.MonkeyPatch, answers: dict[str, JSON | int], argv: list[str]
) -> tuple[int, InterpellationsApi]:
    api = InterpellationsApi(answers)
    client = make_client(raw_dir, api)

    def from_settings(_: object) -> SejmClient:
        return client

    monkeypatch.setattr(SejmClient, "from_settings", from_settings)
    return fetch.main(argv), api


@pytest.mark.parametrize("other", ["69", "--all", "--prints"])
def test_option_excludes_the_others(other: str) -> None:
    with pytest.raises(SystemExit) as e:
        fetch.main(["--interpellations", other])
    assert e.value.code == 2


def test_option_downloads_only_the_interpellations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, api = run_main(tmp_path, monkeypatch, {**two_sittings(), **three()}, ["--interpellations"])

    assert code == 0
    assert set(api.requested) == set(three())
    assert re.search(r"interpellations: 3\b", capsys.readouterr().out)
    assert not (tmp_path / "term10/versions").exists()  # too big to keep a copy a day


@pytest.mark.parametrize("broken", [LIST, body_path(2), reply_path(1, "BBB222")])
def test_option_fails_with_exit_code_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], broken: str
) -> None:
    code, _ = run_main(tmp_path, monkeypatch, {**three(), broken: 503}, ["--interpellations"])

    assert code == 1
    assert f"failed: {broken}\n" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["--all"], ["--prints"], ["2"]])
def test_other_downloads_leave_the_interpellations_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    code, api = run_main(tmp_path, monkeypatch, {**two_sittings(), **three()}, argv)

    assert code == 0
    assert (PRINTS if argv != ["2"] else "term10/votings/2") in api.requested
    assert not [p for p in api.requested if "interpellations" in p]


def test_make_target_runs_the_option() -> None:
    makefile = (Path(__file__).parent.parent.parent / "Makefile").read_text(encoding="utf-8")

    assert re.search(
        r"^fetch-interpellations:.*\n\t.*python -m sejm\.ingest\.fetch --interpellations\s*$", makefile, re.M
    )


# --- parse_body: real bodies ---


@pytest.mark.parametrize(
    ("name", "num"),
    [
        ("15692", 15692),  # <li> <p>..</p> </li>, an unclosed <p> in a list item and in the signature, <br>
        ("6339", 6339),  # lists inside list items, links separated by <br>
        ("15092-reply-DRPL5Z", 15092),  # a table with empty cells, <ol start="3">, footnotes in <sup>
        ("9637-reply-DHQHLE", 9637),  # the text is in a PDF: attachments section
    ],
)
def test_real_body(name: str, num: int) -> None:
    html = (FIXTURES / f"{name}.html").read_text(encoding="utf-8")
    expected = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))

    assert parse_body(html, num=num) == expected


# --- parse_body: single rules ---


def page(content: str, h1: str = "<h1>Interpelacja nr 5</h1>") -> str:
    return (
        '<!DOCTYPE html>\n<html lang="pl">\n<head>\n<meta name="charset" content="utf-8">\n'
        "<title>Interpelacja w sprawie czegoś</title>\n</head>\n<body>\n"
        f"{h1}\n{content}\n</body>\n</html>"
    )


def parse(content: str) -> list[str]:
    return parse_body(page(content), num=5)


def test_paragraphs_in_document_order_without_title_and_heading() -> None:
    assert parse("<p>Szanowny Panie,</p>\n<ol><li>Czy?</li></ol>\n<p>Z poważaniem</p>") == [
        "Szanowny Panie,",
        "1. Czy?",
        "Z poważaniem",
    ]


def test_body_with_no_content_has_no_paragraphs() -> None:
    assert parse('<p class="int-title">w sprawie czegoś</p>') == []


def test_unclosed_paragraph_ends_where_the_next_one_starts() -> None:
    assert parse("<p>pytania:<p> 1. Czy?<p> 2. Kiedy?</p>") == ["pytania:", "1. Czy?", "2. Kiedy?"]


def test_unclosed_paragraph_ends_where_a_list_starts() -> None:
    assert parse("<p>pytania:<ol><li>Czy?</li></ol>Dziękuję.") == ["pytania:", "1. Czy?", "Dziękuję."]


@pytest.mark.parametrize("tag", ["h1", "h2", "h4", "blockquote", "dt", "dd", "section", "pre"])
def test_other_blocks_are_paragraphs_of_their_own(tag: str) -> None:
    # Authors do use <h1> in the text (21929): only the first one is the heading of the page.
    assert parse(f"a<{tag}>Uzasadnienie</{tag}>b") == ["a", "Uzasadnienie", "b"]


def test_hr_ends_a_paragraph() -> None:
    assert parse("a<hr>b") == ["a", "b"]


def test_br_ends_a_paragraph() -> None:
    assert parse("<p>Z upoważnienia Ministra<br>\nJan Kowalski<br/>Podsekretarz Stanu<br>  </p>") == [
        "Z upoważnienia Ministra",
        "Jan Kowalski",
        "Podsekretarz Stanu",
    ]


@pytest.mark.parametrize("empty", ["<p></p>", "<p> \n </p>", "<p>&nbsp;</p>", "<p><b> </b></p>", "<br><br>"])
def test_empty_paragraphs_are_left_out(empty: str) -> None:
    assert parse(f"<p>a</p>{empty}<p>b</p>") == ["a", "b"]


@pytest.mark.parametrize("content", ["Tekst bez akapitu", "<div>Tekst bez akapitu</div>"])
def test_text_outside_a_paragraph_is_not_lost(content: str) -> None:
    assert parse(f"<p>Akapit</p>\n{content}\n<p>Akapit</p>") == ["Akapit", "Tekst bez akapitu", "Akapit"]


def test_inline_tags_do_not_split_words_or_paragraphs() -> None:
    html = '<p><strong>Uwa</strong>ga: <em>ważne</em>, <a href="https://a.pl/?b=1&amp;c=2">link</a>.</p>'
    assert parse(html) == ["Uwaga: ważne, link."]


# lists


def test_ul_items_get_a_dash() -> None:
    assert parse("<ul>\n <li>pierwszy;</li>\n <li>drugi.</li>\n</ul>") == ["- pierwszy;", "- drugi."]


def test_every_ol_counts_from_one() -> None:
    assert parse("<ol><li>a</li><li>b</li></ol><ol><li>c</li></ol>") == ["1. a", "2. b", "1. c"]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ('<ol start="3"><li>a</li><li>b</li></ol>', ["3. a", "4. b"]),
        ('<ol><li>a</li><li value="5">b</li><li>c</li></ol>', ["1. a", "5. b", "6. c"]),
        ('<ol start="3"><li value="7">a</li></ol>', ["7. a"]),
        ('<ol start="x"><li>a</li><li value="">b</li></ol>', ["1. a", "2. b"]),
    ],
    ids=["start", "value", "value wins over start", "not a number"],
)
def test_ol_start_and_li_value(html: str, expected: list[str]) -> None:
    assert parse(html) == expected


def test_number_stands_with_the_first_paragraph_of_the_item() -> None:
    html = (
        "<ol>\n <li> <p>Jaki jest koszt dla:<br> a) budżetu,<br> b) gmin?</p> </li>\n"
        " <li><p>Czy?</p></li></ol>"
    )
    assert parse(html) == ["1. Jaki jest koszt dla:", "a) budżetu,", "b) gmin?", "2. Czy?"]


def test_unclosed_list_items() -> None:
    assert parse("<ol><li>Czy?<li>Kiedy?</ol><p>Dziękuję.</p>") == ["1. Czy?", "2. Kiedy?", "Dziękuję."]


def test_nested_list_does_not_disturb_the_outer_numbers() -> None:
    html = (
        "<ol><li><p>Prawo:</p><ul><li>a</li><li>b</li></ul></li>"
        "<li>Koszty:<ol><li>c</li></ol></li><li>d</li></ol>"
    )
    assert parse(html) == ["1. Prawo:", "- a", "- b", "2. Koszty:", "1. c", "3. d"]


# tables


def test_table_row_is_one_paragraph() -> None:
    html = (
        "<p>Dane:</p><table><thead><tr><th>Rok</th><th>Kwota</th></tr></thead><tbody>\n"
        " <tr>\n  <td> <p><b>2024</b></p> </td>\n  <td> <p>1&nbsp;200 zł</p> </td>\n </tr>\n"
        "</tbody></table><p>Koniec</p>"
    )
    assert parse(html) == ["Dane:", "Rok | Kwota", "2024 | 1 200 zł", "Koniec"]


def test_paragraphs_and_line_breaks_inside_a_cell_do_not_split_the_row() -> None:
    html = "<table><tr><td><p>Szkoła</p><p>podstawowa</p></td><td>10<br>osób</td></tr></table>"
    assert parse(html) == ["Szkoła podstawowa | 10 osób"]


def test_empty_cell_keeps_its_place() -> None:
    html = "<table><tr><td>a</td><td> </td><td>c</td></tr><tr><td></td><td>b</td></tr></table>"
    assert parse(html) == ["a | | c", "| b"]


def test_row_of_empty_cells_is_left_out() -> None:
    html = "<table><tr><td> </td><td><p>&nbsp;</p></td></tr><tr><td>a</td><td>b</td></tr></table>"
    assert parse(html) == ["a | b"]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<table><caption>Tabela 1</caption><tr><td>a</td><td>b</td></tr></table>", ["Tabela 1", "a | b"]),
        ("<table><tr><td>a</td></tr><p>Czy?</p><ol><li>Kiedy?</li></ol>", ["a", "Czy?", "1. Kiedy?"]),
        ("<table><tr><td>a</td></tr>Uwaga<tr><td>b</td></tr></table>", ["a", "Uwaga", "b"]),
    ],
    ids=["caption", "unclosed table", "between rows"],
)
def test_text_in_a_table_outside_its_cells_is_not_lost(html: str, expected: list[str]) -> None:
    assert parse(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<table><tr><td>1 km<sup>2</sup></td><td>b</td></tr></table>", ["1 km² | b"]),
        ("<table><tr><td>a<td>b<tr><td>c</table><p>d</p>", ["a | b", "c", "d"]),
        ("<table><tr><td>Koszty<h3>rok 2024</h3>kwota</td></tr></table>", ["Koszty rok 2024 kwota"]),
        ("<table><tr><td>a<h1>b</h1>c</td></tr></table>", ["a b c"]),
    ],
    ids=["sup", "unclosed cells and rows", "heading", "h1"],
)
def test_content_of_cells(html: str, expected: list[str]) -> None:
    assert parse(html) == expected


def test_table_inside_a_cell_loses_no_text() -> None:
    html = "<table><tr><td>a<table><tr><td>b</td></tr></table>c</td><td>d</td></tr></table><p>e</p>"
    assert re.findall(r"\w", " ".join(parse(html))) == ["a", "b", "c", "d", "e"]


# header and attachments


def test_unclosed_header_paragraph_does_not_swallow_the_content() -> None:
    assert parse('<p class="intAuthor">Zgłaszający: X<p>treść</p>') == ["treść"]


@pytest.mark.parametrize("css", ["int-recipient", "int-title", "intAuthor", "intDateTresc", "intDate"])
def test_header_paragraphs_are_dropped(css: str) -> None:
    assert parse(f'<p class="{css}">nagłówek</p><p>treść</p>') == ["treść"]


def test_paragraph_with_another_class_is_content() -> None:
    assert parse('<p class="right">Suwałki, dn. 12 czerwca 2024 r.</p><p>Panie Ministrze!</p>') == [
        "Suwałki, dn. 12 czerwca 2024 r.",
        "Panie Ministrze!",
    ]


def test_attachments_section_is_dropped() -> None:
    html = (
        '<p>W załączniku.</p>\n<h2 class="attachments">Załączniki</h2><ol class="attachments-list">'
        '<li><a id="main_reply" href="https://a.pl/i5.pdf" target="_blank">odp.pdf</a></li>'
        '<li><a href="https://a.pl/i5-2.pdf">dane.xlsx</a></li></ol>'
    )
    assert parse(html) == ["W załączniku."]


# text


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("  a \r\n\t b  ", "a b"),
        ("a&nbsp;b\u00a0 c", "a b c"),
        ("&#167; 2 &amp; &bdquo;x&rdquo;", "§ 2 & „x”"),
        ("a &lt;b&gt; c", "a <b> c"),
        ("26 414 km<sup>2</sup>.", "26 414 km²."),
        ("26 414 km<SUP> 2 </SUP>.", "26 414 km²."),
        ("m<sup><i>-3</i></sup>", "m⁻³"),
        ("CO<sub>2</sub>", "CO₂"),
        ("ustawy<sup>[1]</sup>.", "ustawy^{[1]}."),
        ("x<sub>max</sub>", "x_{max}"),
        ("pkt<sup>1)</sup>", "pkt^{1⁾}"),
        ("a<sup> </sup>b", "ab"),
        ("oświatowe</i><sup>[2]</sup></sup> odpowiada", "oświatowe^{[2]} odpowiada"),  # reply DWWJ3D
    ],
)
def test_text_is_cleaned_like_statements(html: str, text: str) -> None:
    assert parse(f"<p>{html}</p>") == [text]


# heading


@pytest.mark.parametrize("h1", ["<h1>Interpelacja nr 5</h1>", "<h1>Odpowiedź na interpelację nr 5</h1>"])
def test_heading_of_a_question_and_of_a_reply(h1: str) -> None:
    assert parse_body(page("<p>a</p>", h1), num=5) == ["a"]


@pytest.mark.parametrize(
    "html",
    [
        page("<p>a</p>", "<h1>Interpelacja nr 6</h1>"),
        page("<p>a</p>", "<h1>Interpelacja nr 55</h1>"),
        page("<p>a</p>", "<h1>Odpowiedź na interpelację nr 15</h1>"),
        page("<p>a</p>", "<h1>Interpelacja</h1>"),
        page("<p>Interpelacja nr 5</p>", ""),
        "",
        '{"error": "overloaded"}',
    ],
    ids=["other", "longer", "longer reply", "no number", "no h1", "empty", "not HTML"],
)
def test_wrong_or_missing_heading_is_an_error(html: str) -> None:
    with pytest.raises(InterpellationParseError):
        parse_body(html, num=5)
