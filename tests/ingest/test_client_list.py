"""Paged lists: SejmClient.get_list. No real network: httpx.MockTransport.

Contract under test (sejm.ingest.client):
- get_list(path, page_size=1000) -> list[JSON]: every entry of a paged list, in the order of the API
    - always asks the API, a cached copy is never the answer
    - requests {path}?limit={page_size}&offset={entries received so far} until X-Total-Count entries
    - one cache file, raw_dir/{path}.json, with the whole list; written only when the list is complete
    - ApiError, with the old cache file untouched: a failed page, invalid JSON, a page that is not a list,
      a missing or invalid X-Total-Count, a total of 0, an empty page before the
      total, the same `num` twice (the list moved while it was being read)
    - entries are not judged otherwise: one without `num` is passed on as it is
    - throttling, retries and User-Agent as for every other request
- get_json and get_html still reject query strings: their cache files have no name for them
"""

import json
from pathlib import Path

import httpx
import pytest

from sejm.ingest.client import ApiError, SejmClient
from sejm.jsontypes import JSON

from .test_client import BASE, FakeTime, make_client

PATH = "term10/interpellations"


class PagedApi:
    """Serves `entries` with limit/offset like the Sejm API (50 by default) and records the requests."""

    def __init__(self, entries: list[JSON], *, total: str | None = "", max_page: int = 1000) -> None:
        self.entries = entries
        self.total = str(len(entries)) if total == "" else total
        self.max_page = max_page
        self.requests: list[httpx.Request] = []
        self.answers: dict[int, httpx.Response] = {}  # answer to the n-th request (from 0) instead of a page

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.requests) > 20:
            raise AssertionError("the client does not stop paging")
        planned = self.answers.get(len(self.requests) - 1)
        if planned is not None:
            return planned
        offset = int(request.url.params.get("offset", "0"))
        limit = min(int(request.url.params.get("limit", "50")), self.max_page)
        headers = {} if self.total is None else {"X-Total-Count": self.total}
        return httpx.Response(200, json=self.entries[offset : offset + limit], headers=headers)

    def pages(self) -> list[tuple[str | None, str | None]]:
        """(limit, offset) of every request."""
        return [(r.url.params.get("limit"), r.url.params.get("offset")) for r in self.requests]


def numbered(*nums: int) -> list[JSON]:
    return [{"num": n, "title": f"Interpelacja w sprawie żółci nr {n}"} for n in nums]


def files(raw_dir: Path) -> list[str]:
    return sorted(str(p.relative_to(raw_dir)) for p in raw_dir.rglob("*") if p.is_file())


def cached(raw_dir: Path) -> JSON:
    data: JSON = json.loads((raw_dir / f"{PATH}.json").read_text(encoding="utf-8"))
    return data


def with_old_copy(raw_dir: Path) -> str:
    """Puts an earlier list into the cache and returns the text of its file."""
    target = raw_dir / f"{PATH}.json"
    target.parent.mkdir(parents=True)
    text = json.dumps(numbered(1))
    target.write_text(text, encoding="utf-8")
    return text


# --- paging ---


def test_pages_are_joined_in_order(tmp_path: Path) -> None:
    api = PagedApi(numbered(1, 2, 3, 5, 8))

    assert make_client(tmp_path, api).get_list(PATH, page_size=2) == numbered(1, 2, 3, 5, 8)

    assert api.pages() == [("2", "0"), ("2", "2"), ("2", "4")]
    assert {str(r.url.copy_with(query=None)) for r in api.requests} == {f"{BASE}/{PATH}"}


def test_no_request_after_a_full_last_page(tmp_path: Path) -> None:
    api = PagedApi(numbered(1, 2, 3, 4))

    assert make_client(tmp_path, api).get_list(PATH, page_size=2) == numbered(1, 2, 3, 4)

    assert api.pages() == [("2", "0"), ("2", "2")]


def test_default_page_size_is_1000(tmp_path: Path) -> None:
    api = PagedApi(numbered(*range(1, 1202)))

    assert len(make_client(tmp_path, api).get_list(PATH)) == 1201

    assert api.pages() == [("1000", "0"), ("1000", "1000")]


def test_page_shorter_than_asked_for_loses_no_entries(tmp_path: Path) -> None:
    # The server may have a limit of its own: the next offset counts entries received, not asked for.
    api = PagedApi(numbered(1, 2, 3, 4, 5), max_page=2)

    assert make_client(tmp_path, api).get_list(PATH, page_size=4) == numbered(1, 2, 3, 4, 5)


def test_entries_without_a_number_are_passed_on(tmp_path: Path) -> None:
    # Skipping malformed entries is up to the caller; two of them are not "the same num twice".
    entries: list[JSON] = [*numbered(1), {}, {}, "?", None, *numbered(2)]

    assert make_client(tmp_path, PagedApi(entries)).get_list(PATH, page_size=2) == entries


# --- cache ---


def test_whole_list_is_saved_in_one_file(tmp_path: Path) -> None:
    make_client(tmp_path, PagedApi(numbered(1, 2, 3))).get_list(PATH, page_size=2)

    assert files(tmp_path) == [f"{PATH}.json"]
    assert cached(tmp_path) == numbered(1, 2, 3)


def test_list_is_always_fresh(tmp_path: Path) -> None:
    make_client(tmp_path, PagedApi(numbered(1, 2))).get_list(PATH, page_size=2)
    api = PagedApi(numbered(1, 2, 3))

    assert make_client(tmp_path, api).get_list(PATH, page_size=2) == numbered(1, 2, 3)

    assert len(api.requests) == 2
    assert cached(tmp_path) == numbered(1, 2, 3)


def test_saved_list_can_be_read_with_get_json(tmp_path: Path) -> None:
    api = PagedApi(numbered(1, 2, 3))
    client = make_client(tmp_path, api)
    client.get_list(PATH, page_size=2)

    assert client.get_json(PATH) == numbered(1, 2, 3)
    assert len(api.requests) == 2


# --- incomplete or unusable answers ---


@pytest.mark.parametrize("total", [None, "abc", "-1", "2.5"])
def test_missing_or_invalid_total_is_an_error(tmp_path: Path, total: str | None) -> None:
    old = with_old_copy(tmp_path)

    with pytest.raises(ApiError):
        make_client(tmp_path, PagedApi(numbered(1, 2), total=total)).get_list(PATH, page_size=5)

    assert files(tmp_path) == [f"{PATH}.json"]
    assert (tmp_path / f"{PATH}.json").read_text(encoding="utf-8") == old


def test_empty_page_before_the_total_is_an_error(tmp_path: Path) -> None:
    old = with_old_copy(tmp_path)

    with pytest.raises(ApiError):
        make_client(tmp_path, PagedApi(numbered(1, 2, 3), total="5")).get_list(PATH, page_size=2)

    assert files(tmp_path) == [f"{PATH}.json"]
    assert (tmp_path / f"{PATH}.json").read_text(encoding="utf-8") == old


def test_empty_list_is_an_error(tmp_path: Path) -> None:
    # A term always has entries: an empty answer is an outage and must not replace a good copy.
    old = with_old_copy(tmp_path)

    with pytest.raises(ApiError):
        make_client(tmp_path, PagedApi([])).get_list(PATH, page_size=2)

    assert (tmp_path / f"{PATH}.json").read_text(encoding="utf-8") == old


@pytest.mark.parametrize("nums", [(1, 2, 2, 3), (1, 1, 2, 3)], ids=["across pages", "on one page"])
def test_same_number_twice_is_an_error(tmp_path: Path, nums: tuple[int, ...]) -> None:
    old = with_old_copy(tmp_path)

    with pytest.raises(ApiError):
        make_client(tmp_path, PagedApi(numbered(*nums))).get_list(PATH, page_size=2)

    assert (tmp_path / f"{PATH}.json").read_text(encoding="utf-8") == old


@pytest.mark.parametrize(
    "page",
    [
        httpx.Response(200, json={"error": "overloaded"}, headers={"X-Total-Count": "4"}),
        httpx.Response(200, text="<html>maintenance</html>", headers={"X-Total-Count": "4"}),
        httpx.Response(404),
    ],
    ids=["not a list", "not JSON", "404"],
)
@pytest.mark.parametrize("broken_request", [0, 1])
def test_unusable_page_is_an_error_and_keeps_the_old_file(
    tmp_path: Path, page: httpx.Response, broken_request: int
) -> None:
    old = with_old_copy(tmp_path)
    api = PagedApi(numbered(1, 2, 3, 4))
    api.answers[broken_request] = page

    with pytest.raises(ApiError):
        make_client(tmp_path, api).get_list(PATH, page_size=2)

    assert files(tmp_path) == [f"{PATH}.json"]
    assert (tmp_path / f"{PATH}.json").read_text(encoding="utf-8") == old


def test_incomplete_first_download_leaves_no_file(tmp_path: Path) -> None:
    api = PagedApi(numbered(1, 2, 3, 4))
    api.answers[1] = httpx.Response(404)

    with pytest.raises(ApiError):
        make_client(tmp_path, api).get_list(PATH, page_size=2)

    assert files(tmp_path) == []


# --- the same manners as every other request ---


def test_failed_page_is_retried(tmp_path: Path) -> None:
    api = PagedApi(numbered(1, 2, 3))
    api.answers[1] = httpx.Response(503)
    api.answers[2] = httpx.Response(429)

    assert make_client(tmp_path, api).get_list(PATH, page_size=2) == numbered(1, 2, 3)

    assert api.pages() == [("2", "0"), ("2", "2"), ("2", "2"), ("2", "2")]


def test_exhausted_retries_are_an_error(tmp_path: Path) -> None:
    old = with_old_copy(tmp_path)
    api = PagedApi(numbered(1, 2, 3))
    api.answers.update({n: httpx.Response(503) for n in range(1, 10)})

    with pytest.raises(ApiError):
        make_client(tmp_path, api, retries=2).get_list(PATH, page_size=2)

    assert len(api.requests) == 1 + 3
    assert (tmp_path / f"{PATH}.json").read_text(encoding="utf-8") == old


def test_pages_respect_the_politeness_limit(tmp_path: Path) -> None:
    time = FakeTime()
    make_client(tmp_path, PagedApi(numbered(1, 2, 3)), time, min_interval_s=1.5).get_list(PATH, page_size=1)

    assert time.sleeps == [1.5, 1.5]


def test_user_agent_is_sent_with_every_page(tmp_path: Path) -> None:
    api = PagedApi(numbered(1, 2, 3))
    client = SejmClient(
        BASE, tmp_path, transport=httpx.MockTransport(api), min_interval_s=0.0, user_agent="sejm-test/1 (x)"
    )
    client.get_list(PATH, page_size=2)

    assert [r.headers["User-Agent"] for r in api.requests] == ["sejm-test/1 (x)"] * 2


def corrupt_gzip() -> httpx.Response:
    return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"not gzip"))


def test_corrupt_compression_is_retried(tmp_path: Path) -> None:
    answers = iter([corrupt_gzip(), httpx.Response(200, text="<p>a</p>")])

    assert make_client(tmp_path, lambda _: next(answers)).get_html("term10/x") == "<p>a</p>"


def test_corrupt_compression_every_time_is_an_api_error(tmp_path: Path) -> None:
    with pytest.raises(ApiError):
        make_client(tmp_path, lambda _: corrupt_gzip(), retries=1).get_html("term10/x")

    assert files(tmp_path) == []


@pytest.mark.parametrize("status", [204, 302])
def test_answer_without_content_is_an_error_and_is_not_saved(tmp_path: Path, status: int) -> None:
    # A redirect is not followed: its empty page must not land in the cache as if it were the answer.
    with pytest.raises(ApiError):
        make_client(tmp_path, lambda _: httpx.Response(status, headers={"Location": "/x"})).get_html(
            "term10/x"
        )

    assert files(tmp_path) == []


@pytest.mark.parametrize("query", ["?limit=50&offset=0", "?x", "#top"])
def test_get_json_and_get_html_still_reject_query_strings(tmp_path: Path, query: str) -> None:
    api = PagedApi(numbered(1))
    client = make_client(tmp_path, api)

    with pytest.raises(ValueError):
        client.get_json(PATH + query)
    with pytest.raises(ValueError):
        client.get_html(f"{PATH}/1/body{query}")

    assert api.requests == []
