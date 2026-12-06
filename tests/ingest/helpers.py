"""Shared helpers for the statement parser tests."""

import re
from datetime import date
from pathlib import Path

from sejm.ingest.statements import DayOverview, Statement, parse_statement

FIXTURES = Path(__file__).parent.parent / "fixtures" / "statements"
FILE_RE = re.compile(r"t(\d+)_p(\d+)_(\d{4}-\d{2}-\d{2})_(\d+)\.html")
# Layout written by the ingest: data/raw/term10/proceedings/69/2026-11-18/transcripts/2.html
RAW_PATH_RE = re.compile(r"term(\d+)/proceedings/(\d+)/(\d{4}-\d{2}-\d{2})/transcripts/(\d+)\.html$")

STATEMENT_FILES = sorted(FIXTURES.glob("t*_p*_*_[0-9]*.html"))


def parse_file(path: Path) -> Statement | DayOverview:
    m = FILE_RE.fullmatch(path.name) or RAW_PATH_RE.search(path.as_posix())
    assert m, f"cannot read term/sitting/date/num from path: {path}"
    return parse_statement(
        path.read_text(encoding="utf-8"),
        term=int(m[1]),
        sitting=int(m[2]),
        day=date.fromisoformat(m[3]),
        num=int(m[4]),
    )


def page(
    paragraphs: str,
    *,
    speaker: str = "Poseł Jan Kowalski",
    agenda_heading: str | None = "7. punkt porządku dziennego:",
    agenda_title: str = "Pytania w sprawach bieżących.",
    h1: str = "10. kadencja,  69. posiedzenie, 2. dzień (18-11-2026)",
    overview_link: bool = True,
) -> str:
    """Minimal statement HTML with the same structure as the API returns (CRLF, like the original)."""
    agenda = (
        f'<h2 class="punkt">{agenda_heading}</h2>\n<p class="punkt-tytul">\n{agenda_title}\n</p>\n'
        if agenda_heading
        else ""
    )
    h1_html = f"<h1>{h1}\n</h1>\n" if h1 else ""
    link = '<a class="przebieg" href="0#002">Przebieg posiedzenia</a>\n' if overview_link else ""
    doc = (
        '<!DOCTYPE html>\n<html lang="pl">\n<head>\n<title>test</title>\n</head>\n<body>\n<blockquote>\n'
        f'{h1_html}{agenda}\n<h2 class="mowca">{speaker}:</h2>\n{paragraphs}\n<br>\n{link}'
        "</blockquote>\n</body>\n</html>\n"
    )
    return doc.replace("\n", "\r\n")


def parse_page(html: str, *, num: int = 2) -> Statement:
    result = parse_statement(html, term=10, sitting=69, day=date(2026, 11, 18), num=num)
    assert isinstance(result, Statement)
    return result
