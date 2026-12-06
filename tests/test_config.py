"""Settings validation: values that would break the client fail at startup, with a clear message."""

from typing import Any

import pytest
from pydantic import ValidationError

from sejm.config import Settings


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize("field", ["requests_per_second", "request_timeout_s"])
@pytest.mark.parametrize("value", [0, -1.0])
def test_rate_and_timeout_must_be_positive(field: str, value: float) -> None:
    with pytest.raises(ValidationError, match=field):
        settings(**{field: value})


def test_defaults_are_valid() -> None:
    s = settings()

    assert s.requests_per_second == 1.0
    assert s.request_timeout_s == 60.0
