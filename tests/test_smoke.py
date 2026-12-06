"""Only checks that the package and settings load."""

from sejm.config import Settings


def test_default_settings() -> None:
    s = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert s.term == 10
    assert s.api_base.startswith("https://api.sejm.gov.pl")
