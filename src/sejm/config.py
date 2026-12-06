"""Konfiguracja z zmiennych środowiskowych / pliku .env."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="SEJM_", extra="ignore")

    database_url: str = "postgresql://sejm:sejm@localhost:5433/sejm"
    api_base: str = "https://api.sejm.gov.pl/sejm"
    term: int = 10
    raw_dir: Path = Path("data/raw")
    request_timeout_s: float = 60.0
    requests_per_second: float = 1.0
