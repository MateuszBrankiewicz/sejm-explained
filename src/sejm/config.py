"""Settings from environment variables / the .env file."""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="SEJM_", extra="ignore")

    database_url: str = "postgresql://sejm:sejm@localhost:5433/sejm"
    api_base: str = "https://api.sejm.gov.pl/sejm"
    term: int = 10
    raw_dir: Path = Path("data/raw")
    request_timeout_s: float = Field(default=60.0, gt=0)
    requests_per_second: float = Field(default=0.9, gt=0)  # the API allows 60 requests a minute
    contact_email: str | None = None  # sent in the User-Agent; only the download needs it
