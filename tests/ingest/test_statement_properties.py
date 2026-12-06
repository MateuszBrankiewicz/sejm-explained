"""Group 3: properties that must hold for every statement, without a hand-written expected output.

They run on the fixtures; the `slow` test also runs on everything the ingest saved in data/raw.
"""

import html as html_lib
import re
from collections import Counter
from pathlib import Path

import pytest

from sejm.ingest.statements import Statement

from .helpers import STATEMENT_FILES, parse_file

RAW_DIR = Path(__file__).parent.parent.parent / "data" / "raw"
RAW_FILES = sorted(RAW_DIR.glob("term*/proceedings/*/*/transcripts/*.html")) if RAW_DIR.exists() else []

REMARK_IN_TEXT = re.compile(r"\((?:Dzwonek|Oklaski|Poseł [^:()]+:|Posłanka [^:()]+:|Głos z sali:)")


def statements(paths: list[Path]) -> list[tuple[Path, Statement]]:
    out: list[tuple[Path, Statement]] = []
    for p in paths:
        r = parse_file(p)
        if isinstance(r, Statement):
            out.append((p, r))
    return out


def words(text: str) -> Counter[str]:
    return Counter(re.findall(r"\w+", text.lower()))


def source_words(raw: str) -> Counter[str]:
    """Words of the statement body: from the speaker heading to the "Przebieg posiedzenia" link."""
    raw = raw.replace("\r", "")
    start = raw.index('<h2 class="mowca">')
    start = raw.index("</h2>", start) + len("</h2>")
    end = raw.find('<a class="przebieg"', start)
    if end == -1:
        end = raw.index("</blockquote>", start)
    body = re.sub(r"<[^>]+>", " ", raw[start:end])
    return words(html_lib.unescape(body))


def parsed_words(s: Statement) -> Counter[str]:
    parts: list[str] = []
    for i, seg in enumerate(s.segments):
        if i > 0:
            parts.append(seg.speaker_label)  # labels of later speakers appear in the HTML body as paragraphs
        parts.extend(seg.paragraphs)
        for it in seg.interjections:
            parts.append(f"{it.speaker or ''} {it.text}")
    return words(" ".join(parts))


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
