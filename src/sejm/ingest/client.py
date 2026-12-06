"""Sejm API client: on-disk cache of raw answers, retries with backoff, politeness limit.

The contract is defined by tests/ingest/test_client.py. The client knows nothing about the shape
of the answers: rules such as "transcript not published yet" are passed in as keep=.
"""

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from enum import Enum, auto
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

import httpx

from sejm.config import Settings
from sejm.jsontypes import JSON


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
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self._http = httpx.Client(transport=transport, timeout=timeout_s)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            settings.api_base,
            settings.raw_dir,
            timeout_s=settings.request_timeout_s,
            min_interval_s=1.0 / settings.requests_per_second,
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
            _write_atomic(target, response.text)
            return data
        # Rejected answer: an earlier good copy (refresh=True) is better than e.g. {"statements": []}.
        return data if cached is _Cache.MISSING else cached

    def get_html(self, path: str, refresh: bool = False) -> str:
        path = _normalize(path)
        target = self.raw_dir / f"{path}.html"
        if (cached := _read_cache(target, refresh)) is not None:
            return cached

        text = self._fetch(path).text
        _write_atomic(target, text)
        return text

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

    def _fetch(self, path: str) -> httpx.Response:
        url = f"{self.base_url.rstrip('/')}/{path}"
        for attempt in range(1, self.retries + 1):
            try:
                return self._attempt(path, url)
            except _Retryable as e:
                self._pause(self._backoff_s(attempt, e.retry_after))
        try:
            return self._attempt(path, url)
        except _Retryable as e:
            raise ApiError(f"GET {path} failed after {self.retries + 1} attempts: {e}") from e

    def _attempt(self, path: str, url: str) -> httpx.Response:
        """One request: the response, ApiError for a final failure, _Retryable for a temporary one."""
        self._throttle()
        try:
            response = self._http.get(url)
        except httpx.TimeoutException as e:
            raise _Retryable(f"timeout ({type(e).__name__}: {e})") from e
        except httpx.TransportError as e:
            raise _Retryable(f"connection error ({type(e).__name__}: {e})") from e

        status = response.status_code
        if status == 429:
            raise _Retryable("HTTP 429", retry_after=_retry_after_s(response))
        if status >= 500:
            raise _Retryable(f"HTTP {status}")
        if status >= 400:
            raise ApiError(f"GET {path}: HTTP {status}, not retried")
        return response

    def _backoff_s(self, attempt: int, retry_after: float | None) -> float:
        """Wait after failed attempt n: backoff_s * 2**(n-1), at least Retry-After, at most max_wait_s."""
        wait = self.backoff_s * 2 ** (attempt - 1)
        if retry_after is not None:
            wait = max(wait, retry_after)
        return min(wait, self.max_wait_s)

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
        return max(0.0, float(value))
    except ValueError:  # HTTP-date form: fall back to backoff
        return None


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


def _write_atomic(target: Path, text: str) -> None:
    """Temporary file in the same directory + fsync + rename: an interrupted run leaves no half file.

    mkstemp creates the file as 0600; chmod to 0644 so that data/raw is readable by other users.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
