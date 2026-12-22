"""Settings validation: values that would break the client fail at startup, with a clear message."""

import pytest
from pydantic import ValidationError

from sejm.config import Settings


@pytest.mark.parametrize("value", [0, -1.0])
def test_requests_per_second_must_be_positive(value: float) -> None:
    with pytest.raises(ValidationError, match="requests_per_second"):
        Settings(_env_file=None, requests_per_second=value)  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize("value", [0, -1.0])
def test_request_timeout_must_be_positive(value: float) -> None:
    with pytest.raises(ValidationError, match="request_timeout_s"):
        Settings(_env_file=None, request_timeout_s=value)  # pyright: ignore[reportCallIssue]


def test_defaults_are_valid() -> None:
    s = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    assert s.requests_per_second == 0.9  # the API allows 60 a minute
    assert s.request_timeout_s == 60.0
