"""Parser for the HTML of a single statement from a Sejm transcript.

The contract (models and signature) is defined by the tests in tests/ingest/.
Output format and text normalization rules: tests/fixtures/statements/README.md.
"""

import html as html_lib
import re
from datetime import date
from typing import Literal

from pydantic import BaseModel


class StatementParseError(ValueError):
    """The HTML lacks the expected structure or contradicts the given metadata (e.g. another date)."""


class AgendaItem(BaseModel):
    number: int | None  # None: a title with no numbered heading, e.g. "Oświadczenia." at the end of a day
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


API_BASE = "https://api.sejm.gov.pl/sejm"

_H1 = re.compile(r"<h1>(.*?)</h1>", re.S)
_H1_TEXT = re.compile(r"(\d+)\. kadencja,\s*(\d+)\. posiedzenie,\s*(\d+)\. dzień \((\d{2})-(\d{2})-(\d{4})\)")
_SPEAKER_H2 = re.compile(r'<h2 class="mowca">(.*?)</h2>', re.S)
# The numbered heading is optional: "Oświadczenia." comes as <p class="punkt-tytul"> alone.
_AGENDA = re.compile(
    r'(?:<h2 class="punkt">\s*(\d+)\. punkt porządku dziennego:\s*</h2>\s*)?<p class="punkt-tytul">(.*?)</p>',
    re.S,
)
_PRINTS = re.compile(r"\(druki? nr ([^)]*)\)")
# Superscript digits are kept as part of the number ("123<sup>1</sup>" -> "123¹").
_PRINT_NUMBER = re.compile(r"\d+[⁰¹²³⁴⁵⁶⁷⁸⁹]*(?:-[A-Za-z0-9]+)?")
_PARAGRAPH = re.compile(r"<p>(.*?)</p>", re.S)
_TAG = re.compile(r"<[^>]+>")
# Units and formulas: "m<SUP>2</SUP>" -> "m²", "m<sup>-3</sup>" -> "m⁻³", "CO<sub>2</sub>" -> "CO₂".
# Anything that has no Unicode form stays visible as "^{...}" / "_{...}" instead of being glued to the word.
_SCRIPT = re.compile(r"<(sup|sub)\b[^>]*>(.*?)</\1\s*>", re.I | re.S)
_SCRIPT_CHARS = "0123456789+-\u2212"  # U+2212 is the minus sign
_SUP_MAP = str.maketrans(_SCRIPT_CHARS, "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻")
_SUB_MAP = str.maketrans(_SCRIPT_CHARS, "₀₁₂₃₄₅₆₇₈₉₊₋₋")
SUPERSCRIPT_CHARS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"
SUBSCRIPT_CHARS = "₀₁₂₃₄₅₆₇₈₉₊₋"
# Inside "^{...}" brackets become script brackets, so they cannot end an interjection "(...)" or the "{...}".
_SUP_BRACKETS = str.maketrans("(){}", "⁽⁾⁽⁾")
_SUB_BRACKETS = str.maketrans("(){}", "₍₎₍₎")
_WS = re.compile(r"\s+")
_UNSPOKEN = "(tekst niewygłoszony)"

# Words a speaker label starts with ("Poseł Jan Kowalski", "Sekretarz Stanu w Ministerstwie ...").
_FUNCTIONS = (
    r"(?:Marszałek|Wicemarszałek|Marszałkini|Wicemarszałkini|Poseł|Posłanka|Minister|Wiceminister|Sekretarz"
    r"|Podsekretarz|Prezes|Wiceprezes|Przewodnicząc[ay]|Prezydent|Rzecznik|Prokurator|Zastępca|Szef|Członek"
    r"|Pełnomocnik|Generalny|Główny)"
)
_SPEAKER_LABEL = re.compile(rf"{_FUNCTIONS}\b[^.!?:]*:")
_SPEAKER_INTERJECTION = re.compile(rf"({_FUNCTIONS}\b[^:()]*):\s*(.*)", re.S)
# Stenographer's notes in parentheses; anything else in parentheses is content and stays.
_STENO_NOTES = (
    "Dzwonek",
    "Oklaski",
    "Brawa",
    "Wesołość",
    "Poruszenie",
    "Gwar",
    "Śmiech",
    "Okrzyki",
    "Głos z sali",
    "Głosy z sali",
    "Wypowiedź poza mikrofonem",
    "Wznowienie posiedzenia",
    "Przerwa w posiedzeniu",
    "Posłowie wstają",
    "Minutą ciszy",
)
_STENO_NOTE = re.compile(
    rf"(?:{'|'.join(map(re.escape, _STENO_NOTES))})\b"
)  # whole words: "Gwar", not "Gwarancje"
# The source sometimes loses the closing parenthesis at the end of a paragraph: "... Polskiej. (Oklaski".
# Only a list of known notes counts, so words of the speaker after an unclosed "(" are never removed.
_ANY_NOTE = rf"(?:{'|'.join(map(re.escape, _STENO_NOTES))})"
_UNCLOSED_NOTE = re.compile(rf"\({_ANY_NOTE}(?:, {_ANY_NOTE})*$", re.I)
# The same loss after a heckle: "(Poseł Jan Kowalski: Nieprawda!". Only a whole paragraph with a single
# sentence counts: after a second one it is not clear whose words they are. A small letter after "..." or "."
# means that the sentence goes on.
_UNCLOSED_HECKLE = re.compile(
    rf"\((?:{_FUNCTIONS}|Głosy? z sali)\b[^:()]*:(?:(?![.!?…]\s+[^a-ząćęłńóśźż\s])[^()])*"
)
# A recording played in the chamber can take several paragraphs; "(" opens in the first, ")" ends the last.
_RECORDING = re.compile(rf"\({_FUNCTIONS}\b[^:()]*\bodtwarza nagranie\b[^:()]*:")
_PUNCTUATION = (",", ".", ";", ":", "!", "?", "…")


def format_script(text: str, *, sup: bool) -> str:
    """Format text from <sup> or <sub> as Unicode script when possible, otherwise ^{...} / _{...}."""
    content = _WS.sub(" ", text).strip()
    if not content:
        return ""  # empty <sup> </sup> carries nothing
    compact = content.replace(" ", "")
    if compact and all(ch in _SCRIPT_CHARS for ch in compact):
        return compact.translate(_SUP_MAP if sup else _SUB_MAP)
    content = content.translate(_SUP_BRACKETS if sup else _SUB_BRACKETS)
    return f"{'^' if sup else '_'}{{{content}}}"


def _render_script(m: re.Match[str]) -> str:
    text = html_lib.unescape(_TAG.sub("", m[2]))
    # An empty tag can hold the only space between two words: "emisji<SUB> </SUB>tego".
    return format_script(text, sup=m[1].lower() == "sup") or (" " if text else "")


def _clean(fragment: str) -> str:
    """Strip tags, decode entities, collapse whitespace (including line breaks and NBSP)."""
    fragment = _SCRIPT.sub(_render_script, fragment)
    return _WS.sub(" ", html_lib.unescape(_TAG.sub("", fragment))).strip()


def _top_level_groups(text: str) -> list[tuple[int, int]]:
    """(start, end) of balanced top-level parenthesized groups; unbalanced parentheses are ignored."""
    groups: list[tuple[int, int]] = []
    depth, start = 0, -1
    for i, ch in enumerate(text):
        if ch == "(":
            if depth == 0:
                start = i
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
            if depth == 0:
                groups.append((start, i + 1))
    return groups


def _classify(inner: str) -> tuple[str | None, str] | None:
    """(speaker, text) if the parenthesized text is an interjection, None if it is content."""
    m = _SPEAKER_INTERJECTION.fullmatch(inner)
    if m:
        return m[1].strip(), m[2].strip()
    if _STENO_NOTE.match(inner):
        return None, inner
    return None


def _join(left: str, right: str) -> str:
    """Join text around a removed interjection: no space before punctuation, otherwise one space."""
    left, right = left.rstrip(), right.lstrip()
    if not left or not right or right.startswith(_PUNCTUATION):
        return left + right
    return f"{left} {right}"


def _split_interjections(text: str) -> tuple[str, list[tuple[str | None, str]]]:
    if _UNCLOSED_NOTE.search(text) or _UNCLOSED_HECKLE.fullmatch(text):
        text += ")"
    found: list[tuple[str | None, str]] = []
    out, pos = "", 0
    for start, end in _top_level_groups(text):
        hit = _classify(text[start + 1 : end - 1].strip())
        if hit is None:
            continue
        found.append(hit)
        out = _join(out, text[pos:start]).rstrip()
        pos = end
        # Look ahead so "ludzie (Dzwonek), osoby" becomes "ludzie, osoby".
        rest = text[pos:]
        if rest.lstrip().startswith(_PUNCTUATION):
            pos += len(rest) - len(rest.lstrip())
    out = _join(out, text[pos:])
    return _WS.sub(" ", out).strip(), found


def _is_speaker_label(paragraph: str) -> bool:
    return len(paragraph) <= 200 and _SPEAKER_LABEL.fullmatch(paragraph) is not None


def _join_recordings(paragraphs: list[str]) -> list[str]:
    """Join the paragraphs of a played recording into one; a recording that is never closed stays as it is."""
    joined: list[str] = []
    i = 0
    while i < len(paragraphs):
        text, end = paragraphs[i], i + 1
        if _RECORDING.match(text):
            while (
                not _top_level_groups(text)
                and end < len(paragraphs)
                and not _is_speaker_label(paragraphs[end])
            ):
                text = f"{text} {paragraphs[end]}"
                end += 1
            if _top_level_groups(text) != [(0, len(text))]:
                text, end = paragraphs[i], i + 1
        joined.append(text)
        i = end
    return joined


def _body(doc: str, start: int) -> str:
    end = doc.find('<a class="przebieg"', start)
    if end == -1:
        end = doc.find("</blockquote>", start)
    return doc[start:] if end == -1 else doc[start:end]


def _segments(body: str, main_label: str) -> list[Segment]:
    segments: list[Segment] = []
    current = Segment(speaker_label=main_label, paragraphs=[], interjections=[])
    for paragraph in _join_recordings([p for p in map(_clean, _PARAGRAPH.findall(body)) if p]):
        if _is_speaker_label(paragraph):
            if current.paragraphs or current.interjections:
                segments.append(current)
            current = Segment(speaker_label=paragraph[:-1].strip(), paragraphs=[], interjections=[])
            continue
        text, found = _split_interjections(paragraph)
        # An interjection belongs to the paragraph it was in, or the one before it if it stood alone.
        index = len(current.paragraphs) if text else max(len(current.paragraphs) - 1, 0)
        current.interjections.extend(Interjection(speaker=sp, text=tx, paragraph=index) for sp, tx in found)
        if text:
            current.paragraphs.append(text)
    segments.append(current)
    return segments


def _agenda_item(doc: str) -> AgendaItem | None:
    m = _AGENDA.search(doc)
    if not m:
        return None
    title = _clean(m[2])
    if m[1] is None and not title:  # empty title, no number: e.g. the secretary's announcements
        return None
    prints = _PRINTS.search(title)
    return AgendaItem(
        number=int(m[1]) if m[1] else None,
        title=title,
        prints=_PRINT_NUMBER.findall(prints[1]) if prints else [],
    )


def parse_statement(html: str, *, term: int, sitting: int, day: date, num: int) -> Statement | DayOverview:
    """Parse the HTML of `/term{term}/proceedings/{sitting}/{day}/transcripts/{num}` into a model."""
    doc = html.replace("\r\n", "\n").replace("\r", "\n")

    h1 = _H1.search(doc)
    if not h1:
        raise StatementParseError("no <h1> heading")
    m = _H1_TEXT.search(_clean(h1[1]))
    if not m:
        raise StatementParseError(f"unexpected <h1>: {_clean(h1[1])!r}")
    h1_sitting, sitting_day = int(m[2]), int(m[3])
    try:
        h1_date = date(int(m[6]), int(m[5]), int(m[4]))
    except ValueError as e:
        raise StatementParseError(f"invalid date in <h1>: {m[0]!r}") from e
    # The term is not compared: all pages of sitting 11 of term 10 say "11. kadencja".
    if (h1_sitting, h1_date) != (sitting, day):
        raise StatementParseError(f"<h1> says sitting {h1_sitting}, {h1_date}; expected {sitting}, {day}")

    meta = {
        "term": term,
        "sitting": sitting,
        "sitting_day": sitting_day,
        "date": day,
        "num": num,
        "source_url": f"{API_BASE}/term{term}/proceedings/{sitting}/{day.isoformat()}/transcripts/{num}",
    }
    speaker = _SPEAKER_H2.search(doc)
    if not speaker:
        # The num 0 page is the overview of the whole day, not a single statement.
        return DayOverview(**meta)  # pyright: ignore[reportArgumentType]

    label = _clean(speaker[1]).rstrip(":").strip()
    unspoken = label.endswith(_UNSPOKEN)
    label = label.removesuffix(_UNSPOKEN).strip()
    return Statement(
        **meta,  # pyright: ignore[reportArgumentType]
        agenda_item=_agenda_item(doc),
        speaker_label=label,
        rapporteur=re.search(r"\bSprawozdawca\b", label) is not None,
        unspoken=unspoken,
        segments=_segments(_body(doc, speaker.end()), label),
    )
