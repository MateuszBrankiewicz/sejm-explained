"""Parser for the HTML of a single statement from a Sejm transcript.

The contract (models and signature) is defined by the tests in tests/ingest/.
Implementation: to be written (TDD).
Output format and text normalization rules: tests/fixtures/statements/README.md.
"""

from datetime import date
from typing import Literal

from pydantic import BaseModel


class StatementParseError(ValueError):
    """The HTML lacks the expected structure or contradicts the given metadata (e.g. another date)."""


class AgendaItem(BaseModel):
    number: int
    title: str
    prints: list[str]


class Interjection(BaseModel):
    speaker: str | None
    text: str
    paragraph: int


class Segment(BaseModel):
    speaker_label: str
    paragraphs: list[str]
    interjections: list[Interjection]


class DayOverview(BaseModel):
    kind: Literal["day_overview"] = "day_overview"
    term: int
    sitting: int
    sitting_day: int
    date: date
    num: int
    source_url: str


class Statement(BaseModel):
    kind: Literal["statement"] = "statement"
    term: int
    sitting: int
    sitting_day: int
    date: date
    num: int
    source_url: str
    agenda_item: AgendaItem | None
    speaker_label: str
    rapporteur: bool
    unspoken: bool
    segments: list[Segment]


def parse_statement(html: str, *, term: int, sitting: int, day: date, num: int) -> Statement | DayOverview:
    """Parse the HTML of `/term{term}/proceedings/{sitting}/{day}/transcripts/{num}` into a model."""
    raise NotImplementedError
