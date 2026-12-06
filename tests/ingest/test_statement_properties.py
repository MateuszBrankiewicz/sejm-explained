"""Group 3: properties that must hold for every statement, without a hand-written expected output.

They run on the fixtures; the `slow` test also runs on everything the ingest saved in data/raw.
"""

import html as html_lib
import re
from collections import Counter
from pathlib import Path

import pytest

from sejm.ingest.statements import SUBSCRIPT_CHARS, SUPERSCRIPT_CHARS, Statement

from .helpers import STATEMENT_FILES, page, parse_file

RAW_DIR = Path(__file__).parent.parent.parent / "data" / "raw"
RAW_FILES = sorted(RAW_DIR.glob("term*/proceedings/*/*/transcripts/*.html")) if RAW_DIR.exists() else []

REMARK_IN_TEXT = re.compile(
    r"\((?:Dzwonek|Oklaski|Wypowiedź poza mikrofonem|Poseł [^:()]+:|Posłanka [^:()]+:|Głos z sali:)"
)


def statements(paths: list[Path]) -> list[tuple[Path, Statement]]:
    out: list[tuple[Path, Statement]] = []
    for p in paths:
        r = parse_file(p)
        if isinstance(r, Statement):
            out.append((p, r))
    return out


SCRIPT_ELEMENT = re.compile(r"<(sup|sub)\b[^>]*>.*?</\1\s*>", re.I | re.S)
# One superscript/subscript token in parser output: a Unicode script character or a "^{...}" / "_{...}" group.
SUP_TOKEN = re.compile(rf"[{SUPERSCRIPT_CHARS}]|\^\{{[^{{}}]*\}}")
SUB_TOKEN = re.compile(rf"[{SUBSCRIPT_CHARS}]|_\{{[^{{}}]*\}}")
SUP_MARK, SUB_MARK = "\x01", "\x02"


def script_runs(text: str) -> tuple[int, int]:
    """Number of superscript and subscript runs; adjacent marks (x²³) count as one run."""
    return len(re.findall(f"{SUP_MARK}+", text)), len(re.findall(f"{SUB_MARK}+", text))


def script_mark(m: re.Match[str]) -> str:
    """Mark for a <sup>/<sub> element in the source; an empty one (<sup> </sup>) is dropped by the parser."""
    if not re.sub(r"<[^>]+>|\s", "", m[0][m[0].index(">") + 1 : m[0].rindex("<")]):
        return " "
    return SUP_MARK if m[1].lower() == "sup" else SUB_MARK


def mark_scripts(text: str) -> str:
    return SUB_TOKEN.sub(SUB_MARK, SUP_TOKEN.sub(SUP_MARK, text))


def words(text: str) -> Counter[str]:
    return Counter(re.findall(r"\w+", text.lower()))


def body_html(raw: str) -> str:
    """The statement body: from the speaker heading to the "Przebieg posiedzenia" link."""
    raw = raw.replace("\r", "")
    start = raw.index('<h2 class="mowca">')
    start = raw.index("</h2>", start) + len("</h2>")
    end = raw.find('<a class="przebieg"', start)
    if end == -1:
        end = raw.index("</blockquote>", start)
    return raw[start:end]


def source_words(raw: str) -> Counter[str]:
    """Words of the body; <sup>/<sub> are left out here and checked separately in check_scripts."""
    body = SCRIPT_ELEMENT.sub(" ", body_html(raw))
    body = re.sub(f"[{SUPERSCRIPT_CHARS}{SUBSCRIPT_CHARS}]", " ", body)  # ready-made "m²" in the source
    body = re.sub(r"</?(?:b|i|em|strong|span)\b[^>]*>", "", body, flags=re.I)  # inline tags join words
    body = re.sub(r"<[^>]+>", " ", body)
    return words(html_lib.unescape(body))


def parsed_text(s: Statement) -> str:
    parts: list[str] = []
    for i, seg in enumerate(s.segments):
        if i > 0:
            parts.append(seg.speaker_label)  # labels of later speakers appear in the HTML body as paragraphs
        parts.extend(seg.paragraphs)
        for it in seg.interjections:
            parts.append(f"{it.speaker or ''} {it.text}")
    return " ".join(parts)


def parsed_words(s: Statement) -> Counter[str]:
    text = SUB_TOKEN.sub(" ", SUP_TOKEN.sub(" ", parsed_text(s)))
    return words(text)


def check_scripts(path: Path, s: Statement) -> None:
    """Every <sup>/<sub> in the source shows up as exactly one superscript/subscript run of the right kind."""
    body = html_lib.unescape(body_html(path.read_text(encoding="utf-8")))
    body = SCRIPT_ELEMENT.sub(script_mark, body)
    body = re.sub(r"<[^>]+>", " ", body)
    expected = script_runs(mark_scripts(body))  # also counts ready-made "m²" in the source
    actual = script_runs(mark_scripts(parsed_text(s)))
    assert actual[0] == expected[0], "superscripts lost or added"
    assert actual[1] == expected[1], "subscripts lost or added"


def check_properties(path: Path, s: Statement) -> None:
    assert s.segments, "no segments"
    for seg in s.segments:
        assert seg.speaker_label and seg.speaker_label == seg.speaker_label.strip()
        assert not seg.speaker_label.endswith(":")
        for p in seg.paragraphs:
            assert p, "empty paragraph"
            assert p == p.strip(), f"leading/trailing whitespace: {p[:60]!r}"
            assert "  " not in p, f"double space: {p[:60]!r}"
            assert "\r" not in p and "\n" not in p
            assert not REMARK_IN_TEXT.search(p), f"interjection left in the text: {p[:80]!r}"
        for it in seg.interjections:
            assert it.text
            assert 0 <= it.paragraph < max(len(seg.paragraphs), 1)
    # Nothing lost, nothing added: the same words as in the HTML (order and punctuation may differ).
    expected = source_words(path.read_text(encoding="utf-8"))
    actual = parsed_words(s)
    assert actual == expected, f"missing: {expected - actual}, extra: {actual - expected}"
    check_scripts(path, s)


@pytest.mark.parametrize("path", STATEMENT_FILES, ids=lambda p: p.stem[-3:])
def test_properties_on_fixtures(path: Path) -> None:
    for p, s in statements([path]):
        check_properties(p, s)


@pytest.mark.parametrize("path", STATEMENT_FILES, ids=lambda p: p.stem[-3:])
def test_parsing_is_deterministic(path: Path) -> None:
    assert parse_file(path) == parse_file(path)


@pytest.mark.slow
@pytest.mark.skipif(not RAW_FILES, reason="no downloaded statements in data/raw (run the ingest first)")
def test_properties_on_all_downloaded_statements() -> None:
    failures: list[str] = []
    for p, s in statements(RAW_FILES):
        try:
            check_properties(p, s)
        except AssertionError as e:
            failures.append(f"{p.relative_to(RAW_DIR)}: {e}")
    assert not failures, f"{len(failures)} of {len(RAW_FILES)}:\n" + "\n".join(failures[:20])


# The checks themselves, on synthetic pages written in the ingest's data/raw layout.


@pytest.mark.parametrize(
    "paragraph",
    [
        "Wzór x<sup>2</sup><sup>3</sup> i CO<sub>2</sub>.",
        "Gotowy znak: 2 m² oraz 3 m<sup>2</sup>.",
        "(Poseł Jan Kowalski: Art. 5<sup>a)</sup> jest zły.) Dalej.",
        "Przypis<sup>uwaga {x}</sup> i <sup>pkt 1 lit. a</sup>.",
        "Pusty<sup> </sup> indeks i <sub></sub> obok 2 m<sup>2</sup>.",
    ],
)
def test_checks_accept_correct_parsing_of_scripts(tmp_path: Path, paragraph: str) -> None:
    path = tmp_path / "term10" / "proceedings" / "69" / "2026-11-18" / "transcripts" / "2.html"
    path.parent.mkdir(parents=True)
    path.write_text(page(f"<p>    {paragraph}</p>"), encoding="utf-8")
    s = parse_file(path)
    assert isinstance(s, Statement)
    check_properties(path, s)
