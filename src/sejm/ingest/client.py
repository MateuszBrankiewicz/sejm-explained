"""Sejm API client: on-disk cache of raw answers, retries with backoff, politeness limit.

The contract is defined by tests/ingest/test_client.py. The client knows nothing about the shape
of the answers: rules such as "transcript not published yet" are passed in as keep=.
"""

import contextlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum, auto
from importlib.metadata import version
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

import httpx

from sejm.config import Settings
from sejm.jsontypes import JSON

REPO_URL = "https://github.com/MateuszBrankiewicz/sejm-explained"
# No spaces, brackets or semicolons: the address goes into a comment of the User-Agent header.
_EMAIL = re.compile(r"[^@\s()<>;]+@[^@\s()<>;]+")


class ApiError(RuntimeError):
    """The API did not give a usable answer (4xx, retries exhausted, invalid JSON)."""


class SejmClient:
    def __init__(
        self,
        base_url: str,
        raw_dir: Path,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 60.0,
        retries: int = 3,
        backoff_s: float = 1.0,
        min_interval_s: float = 1.0,
        max_wait_s: float = 60.0,
        user_agent: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if retries < 0:
            raise ValueError(f"retries must be >= 0, got {retries}")
        self.base_url = base_url
        self.raw_dir = Path(raw_dir)
        self.timeout_s = timeout_s
        self.retries = retries
        self.backoff_s = backoff_s
        self.min_interval_s = min_interval_s
        self.max_wait_s = max_wait_s
        self.user_agent = user_agent
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        headers = {"User-Agent": user_agent} if user_agent else None
        self._http = httpx.Client(transport=transport, timeout=timeout_s, headers=headers)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            settings.api_base,
            settings.raw_dir,
            timeout_s=settings.request_timeout_s,
            min_interval_s=1.0 / settings.requests_per_second,
            user_agent=_user_agent(settings.contact_email),
        )

    # --- public API ---

    def get_json(self, path: str, refresh: bool = False, keep: Callable[[JSON], bool] | None = None) -> JSON:
        path = _normalize(path)
        target = self.raw_dir / f"{path}.json"
        cached = _read_json_cache(target)
        if cached is not _Cache.MISSING and not refresh:
            return cached

        response = self._fetch(path)
        try:
            data: JSON = response.json()
        except ValueError as e:
            raise ApiError(f"GET {path}: answer is not valid JSON ({e})") from e
        if keep is None or keep(data):
            write_atomic(target, response.text)
            return data
        # Rejected answer: an earlier good copy (refresh=True) is better than e.g. {"statements": []}.
        return data if cached is _Cache.MISSING else cached

    def get_html(self, path: str, refresh: bool = False, check: Callable[[str], object] | None = None) -> str:
        """check raises ValueError for a page that is not the expected one: it is neither saved nor reused."""
        path = _normalize(path)
        target = self.raw_dir / f"{path}.html"
        if (cached := _read_cache(target, refresh)) is not None and _problem(cached, check) is None:
            return cached

        text = self._fetch(path).text
        if (problem := _problem(text, check)) is not None:
            raise ApiError(f"GET {path}: unexpected page ({problem})")
        write_atomic(target, text)
        return text

    def get_list(self, path: str, page_size: int = 1000) -> list[JSON]:
        """Download every page of a list (always fresh) and save the complete list in one cache file."""
        path = _normalize(path)
        if page_size <= 0:
            raise ValueError(f"page_size must be > 0, got {page_size}")

        items: list[JSON] = []
        seen_nums: set[int] = set()
        total: int | None = None
        while total is None or len(items) < total:
            response = self._fetch(path, params={"limit": page_size, "offset": len(items)})
            page_total = _total_count(path, response)
            if total is None:
                total = page_total
            try:
                page: JSON = response.json()
            except ValueError as e:
                raise ApiError(f"GET {path}: answer is not valid JSON ({e})") from e
            if not isinstance(page, list):
                raise ApiError(f"GET {path}: expected a list, got {type(page).__name__}")
            if not page:
                raise ApiError(f"GET {path}: empty page at offset {len(items)} before total {total}")
            for entry in page:
                if isinstance(entry, dict):
                    num = entry.get("num")
                    if isinstance(num, int) and not isinstance(num, bool):
                        if num in seen_nums:
                            raise ApiError(f"GET {path}: duplicate num {num}")
                        seen_nums.add(num)
            items.extend(page)

        write_atomic(self.raw_dir / f"{path}.json", json.dumps(items, ensure_ascii=False))
        return items

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # --- network ---

    def _fetch(self, path: str, params: dict[str, int] | None = None) -> httpx.Response:
        url = f"{self.base_url.rstrip('/')}/{path}"
        for attempt in range(1, self.retries + 1):
            try:
                return self._attempt(path, url, params)
            except _Retryable as e:
                self._pause(self._backoff_s(attempt, e.retry_after))
        try:
            return self._attempt(path, url, params)
        except _Retryable as e:
            raise ApiError(f"GET {path} failed after {self.retries + 1} attempts: {e}") from e

    def _attempt(self, path: str, url: str, params: dict[str, int] | None = None) -> httpx.Response:
        """One request: the response, ApiError for a final failure, _Retryable for a temporary one."""
        self._throttle()
        try:
            response = self._http.get(url, params=params)
        except httpx.TimeoutException as e:
            raise _Retryable(f"timeout ({type(e).__name__}: {e})") from e
        except httpx.RequestError as e:  # also a body that cannot be decompressed
            raise _Retryable(f"connection error ({type(e).__name__}: {e})") from e

        status = response.status_code
        if status == 429:
            raise _Retryable("HTTP 429", retry_after=_retry_after_s(response))
        if status >= 500:
            raise _Retryable(f"HTTP {status}")
        if status >= 400:
            raise ApiError(f"GET {path}: HTTP {status}, not retried")
        if status != 200:  # a redirect or an answer without content: nothing worth caching
            raise ApiError(f"GET {path}: unexpected HTTP {status}, not retried")
        return response

    def _backoff_s(self, attempt: int, retry_after: float | None) -> float:
        """Wait after failed attempt n: backoff_s * 2**(n-1) up to max_wait_s, or a longer Retry-After."""
        wait = min(self.backoff_s * 2 ** (attempt - 1), self.max_wait_s)
        return wait if retry_after is None else max(wait, retry_after)

    def _throttle(self) -> None:
        """Politeness limit: at least min_interval_s between the starts of network requests."""
        if self._last_request is not None:
            self._pause(self._last_request + self.min_interval_s - self._clock())
        self._last_request = self._clock()

    def _pause(self, seconds: float) -> None:
        if seconds > 0:
            self._sleep(seconds)


class _Retryable(Exception):
    """A temporary failure (5xx, 429, timeout, connection error): worth another attempt."""

    def __init__(self, problem: str, retry_after: float | None = None) -> None:
        super().__init__(problem)
        self.retry_after = retry_after


def _user_agent(contact_email: str | None) -> str:
    """The format the API rules ask for: https://api.sejm.gov.pl/sejm.html#rate_limit"""
    if contact_email is None or not _EMAIL.fullmatch(contact_email):
        raise ValueError(
            "set SEJM_CONTACT_EMAIL in .env to a valid address: the Sejm API requires one in the User-Agent"
        )
    return f"sejm-explained/{version('sejm')} ({REPO_URL}; {contact_email})"


def _problem(text: str, check: Callable[[str], object] | None) -> ValueError | None:
    if check is not None:
        try:
            check(text)
        except ValueError as e:
            return e
    return None


def _total_count(path: str, response: httpx.Response) -> int:
    raw = response.headers.get("X-Total-Count")
    if raw is None or not (raw.isascii() and raw.isdigit()):
        raise ApiError(f"GET {path}: missing or invalid X-Total-Count {raw!r}")
    total = int(raw)
    if total <= 0:
        raise ApiError(f"GET {path}: X-Total-Count must be > 0, got {total}")
    return total


def _normalize(path: str) -> str:
    path = path.strip("/")
    if "?" in path or "#" in path:
        raise ValueError(f"query strings are not supported (no cache file naming for them): {path!r}")
    if not path or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError(f"invalid API path: {path!r}")
    return path


def _retry_after_s(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            at = parsedate_to_datetime(value)
        except ValueError:
            return None
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        seconds = (at - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


class _Cache(Enum):
    MISSING = auto()  # sentinel: JSON null is a valid cached value, so None cannot mean "no file"


def _read_json_cache(target: Path) -> JSON | Literal[_Cache.MISSING]:
    """Cached JSON, or _Cache.MISSING if the file is missing or unreadable (e.g. cut short by a power cut)."""
    try:
        data: JSON = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _Cache.MISSING
    except ValueError:  # JSONDecodeError and UnicodeDecodeError: fetch again and overwrite
        return _Cache.MISSING
    return data


def _read_cache(target: Path, refresh: bool) -> str | None:
    """Cached text, or None when it is missing or refresh=True asks to fetch again."""
    if refresh or not target.is_file():
        return None
    return target.read_text(encoding="utf-8")


def write_atomic(target: Path, content: str | bytes) -> None:
    """Temporary file in the same directory + fsync + rename: an interrupted run leaves no half file.

    mkstemp creates the file as 0600; chmod to 0644 so that data/raw is readable by other users.
    """
    data = content.encode("utf-8") if isinstance(content, str) else content
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
