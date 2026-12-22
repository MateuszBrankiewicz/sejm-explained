"""Sejm API client: retries, cache on disk, politeness limit. No real network: httpx.MockTransport.

Contract under test (sejm.ingest.client):
- SejmClient(base_url, raw_dir, *, transport=None, timeout_s=60.0, retries=3, backoff_s=1.0,
             min_interval_s=1.0, max_wait_s=60.0, user_agent=None, sleep=time.sleep, clock=time.monotonic)
  The settings are public attributes with the same names (base_url, raw_dir, timeout_s, ...).
- SejmClient.from_settings(settings): min_interval_s = 1 / requests_per_second; User-Agent in the format
  the API rules require, "sejm-explained/<version> (<repo url>; <contact_email>)"; ValueError naming
  SEJM_CONTACT_EMAIL when the address is missing or malformed
- get_json(path, refresh=False, keep=None) -> JSON  cached at raw_dir/<path>.json
- get_html(path, refresh=False) -> str              cached at raw_dir/<path>.html
- refresh=True skips the cache read (lists that change retroactively) and overwrites the file
- keep(data) -> bool decides whether a JSON answer is saved; the client itself knows nothing about
  the shape of answers (the "not published yet" rule lives in sejm.ingest.proceedings)
- retried: 5xx, 429, timeout, connection error; wait before attempt n+1 is backoff_s * 2**(n-1),
  capped at max_wait_s; for 429 at least the full Retry-After (seconds or an HTTP date), never capped;
  the min_interval_s limit applies to retries too
- usable as a context manager; close() closes the HTTP connection
- ApiError after the retries run out ("<n> attempts" in the message), or at once for other 4xx
- writes go through a temporary file + fsync + rename, so an interrupted run leaves no half file;
  cache files get mode 0644 (mkstemp alone would give 0600)
- a cache file that is not valid JSON (e.g. truncated by a power cut) counts as missing: fetched again
- refresh=True with keep rejecting the new answer: the cached copy stays and is returned (an API that
  briefly answers {"statements": []} must not erase a day that was already downloaded)
- retries < 0 is rejected in the constructor with ValueError
- assumption: paths have no query string (?limit=...); the client rejects them with ValueError
  until an endpoint needs them and we decide how to name their cache files
"""

import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from sejm.config import Settings
from sejm.ingest.client import ApiError, SejmClient
from sejm.jsontypes import JSON

BASE = "https://api.test/sejm"
Handler = Callable[[httpx.Request], httpx.Response]


class FakeTime:
    """Clock that moves only when the client sleeps (or when a test moves it)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Recorder:
    """Transport handler that answers from a list of responses / exceptions and records the requests."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def ok_json(data: object) -> httpx.Response:
    return httpx.Response(200, json=data)


def ok_html(text: str) -> httpx.Response:
    return httpx.Response(200, text=text, headers={"content-type": "text/html; charset=utf-8"})


def make_client(
    tmp_path: Path, handler: Handler, time: FakeTime | None = None, base: str = BASE, **kwargs: float
) -> SejmClient:
    t = time or FakeTime()
    return SejmClient(
        base,
        tmp_path,
        transport=httpx.MockTransport(handler),
        sleep=t.sleep,
        clock=t.clock,
        **kwargs,  # pyright: ignore[reportArgumentType]
    )


# --- happy path and cache layout ---


def test_get_json_returns_parsed_body_and_hits_base_url(tmp_path: Path) -> None:
    rec = Recorder(ok_json([{"number": 69}]))
    client = make_client(tmp_path, rec)

    assert client.get_json("term10/proceedings") == [{"number": 69}]
    assert str(rec.requests[0].url) == f"{BASE}/term10/proceedings"


def test_get_json_is_saved_next_to_the_path_with_json_suffix(tmp_path: Path) -> None:
    client = make_client(tmp_path, Recorder(ok_json({"a": 1})))
    client.get_json("term10/proceedings/69/2026-11-18/transcripts")

    saved = tmp_path / "term10/proceedings/69/2026-11-18/transcripts.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == {"a": 1}


def test_get_html_matches_the_layout_the_parser_tests_read(tmp_path: Path) -> None:
    # Same layout as RAW_PATH_RE in helpers.py: .../transcripts/2.html
    client = make_client(tmp_path, Recorder(ok_html("<p>Zażółć gęślą jaźń</p>")))

    assert client.get_html("term10/proceedings/69/2026-11-18/transcripts/2") == "<p>Zażółć gęślą jaźń</p>"
    saved = tmp_path / "term10/proceedings/69/2026-11-18/transcripts/2.html"
    assert saved.read_text(encoding="utf-8") == "<p>Zażółć gęślą jaźń</p>"


def test_leading_slash_in_path_does_not_matter(tmp_path: Path) -> None:
    rec = Recorder(ok_json([]))
    client = make_client(tmp_path, rec)
    client.get_json("/term10/proceedings")

    assert str(rec.requests[0].url) == f"{BASE}/term10/proceedings"
    assert (tmp_path / "term10/proceedings.json").exists()


def test_trailing_slash_in_base_url_does_not_double_the_slash(tmp_path: Path) -> None:
    rec = Recorder(ok_json([]))
    make_client(tmp_path, rec, base=BASE + "/").get_json("term10/proceedings")

    assert str(rec.requests[0].url) == f"{BASE}/term10/proceedings"


def test_query_string_is_rejected_until_we_need_it(tmp_path: Path) -> None:
    rec = Recorder(ok_json([]))
    client = make_client(tmp_path, rec)

    with pytest.raises(ValueError):
        client.get_json("term10/interpellations?limit=50&offset=0")
    assert rec.requests == []


def test_second_call_is_served_from_disk_without_network(tmp_path: Path) -> None:
    rec = Recorder(ok_json({"a": 1}))
    client = make_client(tmp_path, rec)
    client.get_json("term10/mp")

    assert client.get_json("term10/mp") == {"a": 1}
    assert len(rec.requests) == 1


def test_cache_survives_a_new_client_instance(tmp_path: Path) -> None:
    # "Ponowne uruchomienie nie pobiera drugi raz tego samego."
    make_client(tmp_path, Recorder(ok_json({"a": 1}))).get_json("term10/mp")

    rec = Recorder(ok_json({"a": 2}))
    assert make_client(tmp_path, rec).get_json("term10/mp") == {"a": 1}
    assert rec.requests == []


def test_refresh_fetches_again_and_overwrites_the_file(tmp_path: Path) -> None:
    rec = Recorder(ok_json({"stage": "I czytanie"}), ok_json({"stage": "II czytanie"}))
    client = make_client(tmp_path, rec)
    client.get_json("term10/prints")

    assert client.get_json("term10/prints", refresh=True) == {"stage": "II czytanie"}
    assert len(rec.requests) == 2
    assert json.loads((tmp_path / "term10/prints.json").read_text(encoding="utf-8")) == {
        "stage": "II czytanie"
    }


def test_refresh_works_for_html_too(tmp_path: Path) -> None:
    rec = Recorder(ok_html("<p>wersja 1</p>"), ok_html("<p>wersja 2</p>"))
    client = make_client(tmp_path, rec)
    path = "term10/proceedings/69/2026-11-18/transcripts/2"
    client.get_html(path)

    assert client.get_html(path, refresh=True) == "<p>wersja 2</p>"
    assert (tmp_path / f"{path}.html").read_text(encoding="utf-8") == "<p>wersja 2</p>"


def test_keep_false_returns_the_answer_but_does_not_save_it(tmp_path: Path) -> None:
    path = "term10/proceedings/72/2026-12-17/transcripts"
    rec = Recorder(ok_json({"statements": []}), ok_json({"statements": [{"num": 0}]}))
    client = make_client(tmp_path, rec)

    def keep(data: JSON) -> bool:
        return isinstance(data, dict) and bool(data.get("statements"))

    assert client.get_json(path, keep=keep) == {"statements": []}
    assert not (tmp_path / f"{path}.json").exists()
    assert client.get_json(path, keep=keep) == {"statements": [{"num": 0}]}
    assert (tmp_path / f"{path}.json").exists()
    assert len(rec.requests) == 2


def test_empty_answers_are_cached_without_keep(tmp_path: Path) -> None:
    # The client is generic: [] and {} are answers like any other.
    rec = Recorder(ok_json([]))
    client = make_client(tmp_path, rec)
    client.get_json("term10/votings/1")
    client.get_json("term10/votings/1")

    assert len(rec.requests) == 1


def test_successful_write_leaves_no_temporary_files(tmp_path: Path) -> None:
    client = make_client(tmp_path, Recorder(ok_json({"a": 1})))
    client.get_json("term10/mp")

    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [
        "term10",
        "term10/mp.json",
    ]


def test_interrupted_write_leaves_no_target_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_replace(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    client = make_client(tmp_path, Recorder(ok_json({"a": 1})))

    with pytest.raises(OSError):
        client.get_json("term10/mp")
    assert not (tmp_path / "term10/mp.json").exists()
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []  # temporary file cleaned up


def test_cache_files_are_readable_by_others(tmp_path: Path) -> None:
    # mkstemp creates 0600 files; data/raw must stay readable e.g. for a container with another uid.
    client = make_client(tmp_path, Recorder(ok_json({"a": 1}), ok_html("<p>x</p>")))
    client.get_json("term10/mp")
    client.get_html("term10/proceedings/69/2026-11-18/transcripts/2")

    for name in ("term10/mp.json", "term10/proceedings/69/2026-11-18/transcripts/2.html"):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o644


def test_write_is_fsynced_before_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        calls.append("fsync")
        real_fsync(fd)

    def replace(src: str, dst: object) -> None:
        calls.append("replace")
        real_replace(src, dst)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    make_client(tmp_path, Recorder(ok_json({"a": 1}))).get_json("term10/mp")

    assert calls == ["fsync", "replace"]


def test_corrupt_cache_file_is_fetched_again(tmp_path: Path) -> None:
    # A power cut can leave an empty or truncated file; it must not break every later run.
    cached = tmp_path / "term10/mp.json"
    cached.parent.mkdir(parents=True)
    cached.write_text('{"a": ', encoding="utf-8")
    rec = Recorder(ok_json({"a": 1}))

    assert make_client(tmp_path, rec).get_json("term10/mp") == {"a": 1}
    assert len(rec.requests) == 1
    assert json.loads(cached.read_text(encoding="utf-8")) == {"a": 1}


def test_refresh_rejected_by_keep_returns_the_cached_copy(tmp_path: Path) -> None:
    path = "term10/proceedings/71/2026-12-02/transcripts"
    rec = Recorder(ok_json({"statements": [{"num": 0}]}), ok_json({"statements": []}))
    client = make_client(tmp_path, rec)

    def keep(data: JSON) -> bool:
        return isinstance(data, dict) and bool(data.get("statements"))

    client.get_json(path, keep=keep)

    assert client.get_json(path, refresh=True, keep=keep) == {"statements": [{"num": 0}]}
    assert len(rec.requests) == 2
    assert json.loads((tmp_path / f"{path}.json").read_text(encoding="utf-8")) == {"statements": [{"num": 0}]}


# --- retries ---


def test_retries_5xx_then_succeeds(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(503), httpx.Response(502), ok_json({"a": 1}))
    client = make_client(tmp_path, rec)

    assert client.get_json("term10/mp") == {"a": 1}
    assert len(rec.requests) == 3


def test_retries_timeout_and_connection_error(tmp_path: Path) -> None:
    # The spike lost local DNS halfway through: connection errors must be retried too.
    rec = Recorder(httpx.ReadTimeout("slow"), httpx.ConnectError("dns"), ok_json({"a": 1}))
    client = make_client(tmp_path, rec)

    assert client.get_json("term10/mp") == {"a": 1}
    assert len(rec.requests) == 3


def test_three_retries_means_four_attempts_then_clear_error(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(503))
    client = make_client(tmp_path, rec)  # default retries=3

    with pytest.raises(ApiError) as exc:
        client.get_json("term10/mp")

    assert len(rec.requests) == 4
    message = str(exc.value)
    assert "term10/mp" in message
    assert "503" in message
    assert re.search(r"\b4 attempts\b", message)


def test_timeout_error_message_names_the_timeout(tmp_path: Path) -> None:
    client = make_client(tmp_path, Recorder(httpx.ReadTimeout("slow")), retries=1)

    with pytest.raises(ApiError, match=r"(?i)timeout"):
        client.get_json("term10/mp")


def test_backoff_grows_between_attempts(tmp_path: Path) -> None:
    time = FakeTime()
    rec = Recorder(httpx.Response(500), httpx.Response(500), httpx.Response(500), ok_json({}))
    client = make_client(tmp_path, rec, time, retries=3, backoff_s=1.0, min_interval_s=0.0)
    client.get_json("term10/mp")

    assert time.sleeps == [1.0, 2.0, 4.0]


def test_429_is_retried(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(429), ok_json({"a": 1}))
    client = make_client(tmp_path, rec)

    assert client.get_json("term10/mp") == {"a": 1}
    assert len(rec.requests) == 2


def test_429_waits_at_least_retry_after(tmp_path: Path) -> None:
    time = FakeTime()
    rec = Recorder(httpx.Response(429, headers={"Retry-After": "5"}), ok_json({}))
    client = make_client(tmp_path, rec, time, backoff_s=1.0, min_interval_s=0.0)
    client.get_json("term10/mp")

    assert sum(time.sleeps) == pytest.approx(5.0)


def test_429_without_retry_after_uses_backoff(tmp_path: Path) -> None:
    time = FakeTime()
    rec = Recorder(httpx.Response(429), ok_json({}))
    client = make_client(tmp_path, rec, time, backoff_s=1.0, min_interval_s=0.0)
    client.get_json("term10/mp")

    assert time.sleeps == [1.0]


def test_long_retry_after_is_respected_in_full(tmp_path: Path) -> None:
    # The API rules: retry after the period in Retry-After, or the client may be blocked.
    time = FakeTime()
    rec = Recorder(httpx.Response(429, headers={"Retry-After": "3600"}), ok_json({}))
    client = make_client(tmp_path, rec, time, min_interval_s=0.0, max_wait_s=60.0)
    client.get_json("term10/mp")

    assert time.sleeps == [3600.0]


def test_retry_after_as_http_date(tmp_path: Path) -> None:
    time = FakeTime()
    at = format_datetime(datetime.now(UTC) + timedelta(seconds=600), usegmt=True)
    rec = Recorder(httpx.Response(429, headers={"Retry-After": at}), ok_json({}))
    client = make_client(tmp_path, rec, time, min_interval_s=0.0)
    client.get_json("term10/mp")

    assert time.sleeps == [pytest.approx(600, abs=5)]


@pytest.mark.parametrize("value", ["soon", "nan", "inf"])
def test_malformed_retry_after_uses_backoff(tmp_path: Path, value: str) -> None:
    time = FakeTime()
    rec = Recorder(httpx.Response(429, headers={"Retry-After": value}), ok_json({}))
    client = make_client(tmp_path, rec, time, backoff_s=1.0, min_interval_s=0.0)
    client.get_json("term10/mp")

    assert time.sleeps == [1.0]


def test_user_agent_is_sent_with_every_request(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(503), ok_json({}))
    client = SejmClient(
        BASE, tmp_path, transport=httpx.MockTransport(rec), sleep=FakeTime().sleep, user_agent="App/1 (x; y)"
    )
    client.get_json("term10/mp")

    assert [r.headers["User-Agent"] for r in rec.requests] == ["App/1 (x; y)"] * 2


def test_from_settings_identifies_the_app_and_its_contact(tmp_path: Path) -> None:
    s = Settings(_env_file=None, raw_dir=tmp_path, contact_email="admin@example.org")  # pyright: ignore[reportCallIssue]
    agent = SejmClient.from_settings(s).user_agent

    assert agent is not None
    assert re.fullmatch(
        r"sejm-explained/\d+\.\d+\.\d+ \(https://github\.com/\S+; admin@example\.org\)", agent
    )


@pytest.mark.parametrize("email", [None, "", "admin", "a@example.org\r\nX: 1", "a@example.org; b)"])
def test_from_settings_requires_a_contact_address(tmp_path: Path, email: str | None) -> None:
    s = Settings(_env_file=None, raw_dir=tmp_path, contact_email=email)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="SEJM_CONTACT_EMAIL"):
        SejmClient.from_settings(s)


def test_retry_respects_the_politeness_limit(tmp_path: Path) -> None:
    # backoff 0.1 s is shorter than the 1 s interval: the retry still waits for the interval.
    time = FakeTime()
    rec = Recorder(httpx.Response(503), ok_json({}))
    client = make_client(tmp_path, rec, time, backoff_s=0.1, min_interval_s=1.0)
    client.get_json("term10/mp")

    assert len(rec.requests) == 2
    assert time.now == pytest.approx(1.0)  # second request sent 1 s after the first


def test_4xx_is_not_retried(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(404))
    client = make_client(tmp_path, rec)

    with pytest.raises(ApiError, match="404"):
        client.get_json("term10/proceedings/999")
    assert len(rec.requests) == 1


def test_failed_request_leaves_no_file_and_is_tried_again_later(tmp_path: Path) -> None:
    client = make_client(tmp_path, Recorder(httpx.Response(503)), retries=0)
    with pytest.raises(ApiError):
        client.get_json("term10/mp")
    assert not (tmp_path / "term10/mp.json").exists()

    rec = Recorder(ok_json({"a": 1}))
    assert make_client(tmp_path, rec).get_json("term10/mp") == {"a": 1}
    assert len(rec.requests) == 1


def test_invalid_json_is_an_error_and_is_not_cached(tmp_path: Path) -> None:
    bad = httpx.Response(200, text="<html>przerwa techniczna</html>")
    client = make_client(tmp_path, Recorder(bad), retries=0)

    with pytest.raises(ApiError):
        client.get_json("term10/mp")
    assert not (tmp_path / "term10/mp.json").exists()


# --- timeout and politeness limit ---


def test_timeout_is_passed_to_every_request(tmp_path: Path) -> None:
    rec = Recorder(httpx.Response(503), ok_json({}), ok_json({}))
    client = make_client(tmp_path, rec, timeout_s=45.0)
    client.get_json("term10/a")  # includes one retry
    client.get_json("term10/b")

    assert len(rec.requests) == 3
    for request in rec.requests:
        assert request.extensions["timeout"]["read"] == 45.0
        assert request.extensions["timeout"]["connect"] == 45.0


def test_waits_between_network_requests(tmp_path: Path) -> None:
    time = FakeTime()
    client = make_client(tmp_path, Recorder(ok_json({})), time, min_interval_s=1.0)

    client.get_json("term10/a")
    time.now += 0.4  # e.g. parsing took 0.4 s
    client.get_json("term10/b")

    assert time.sleeps == [pytest.approx(0.6)]


def test_no_wait_when_enough_time_has_passed(tmp_path: Path) -> None:
    time = FakeTime()
    client = make_client(tmp_path, Recorder(ok_json({})), time, min_interval_s=1.0)

    client.get_json("term10/a")
    time.now += 5.0
    client.get_json("term10/b")

    assert time.sleeps == []


def test_cache_hits_do_not_wait(tmp_path: Path) -> None:
    time = FakeTime()
    client = make_client(tmp_path, Recorder(ok_json({})), time, min_interval_s=1.0)
    client.get_json("term10/a")

    for _ in range(5):
        client.get_json("term10/a")

    assert time.sleeps == []


# --- settings ---


def test_defaults_match_the_roadmap(tmp_path: Path) -> None:
    # Roadmap M1: timeout 60 s, 3 retries with growing backoff, 1-2 requests/s.
    client = SejmClient(BASE, tmp_path)

    assert client.timeout_s == 60.0
    assert client.retries == 3
    assert client.backoff_s == 1.0
    assert client.min_interval_s == 1.0
    assert client.max_wait_s == 60.0


def test_context_manager_closes_the_connection(tmp_path: Path) -> None:
    with make_client(tmp_path, Recorder(ok_json({}))) as client:
        client.get_json("term10/mp")

    # httpx refuses requests on a closed client; match= so that an ApiError (a RuntimeError too) fails
    with pytest.raises(RuntimeError, match="closed"):
        client.get_json("term10/other")


def test_negative_retries_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="retries"):
        SejmClient(BASE, tmp_path, retries=-1)


def test_from_settings_uses_rate_and_timeout(tmp_path: Path) -> None:
    s = Settings(
        contact_email="admin@example.org",
        _env_file=None,  # pyright: ignore[reportCallIssue]
        api_base=BASE,
        raw_dir=tmp_path,
        requests_per_second=2.0,
        request_timeout_s=30.0,
    )
    client = SejmClient.from_settings(s)

    assert client.base_url == BASE
    assert client.raw_dir == tmp_path
    assert client.min_interval_s == 0.5
    assert client.timeout_s == 30.0
