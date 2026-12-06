"""Group 1: real statements from the API -> output matches the reviewed .json file next to each fixture."""

import json
from pathlib import Path
from typing import Any

import pytest

from sejm.ingest.statements import DayOverview, Statement

from .helpers import FIXTURES, STATEMENT_FILES, parse_file


def load_expected(html_path: Path) -> dict[str, Any]:
    return json.loads(html_path.with_suffix(".json").read_text(encoding="utf-8"))


def fixture(num: int) -> Path:
    return FIXTURES / f"t10_p69_2026-11-18_{num:03d}.html"


def test_every_fixture_has_expected_json() -> None:
    assert STATEMENT_FILES, "no fixtures found"
    missing = [p.name for p in STATEMENT_FILES if not p.with_suffix(".json").exists()]
    assert not missing


@pytest.mark.parametrize("path", STATEMENT_FILES, ids=lambda p: p.stem[-3:])
def test_matches_expected_json(path: Path) -> None:
    expected = load_expected(path)
    actual = parse_file(path).model_dump(mode="json")
    # Field-by-field comparison gives a clearer failure message than one big assert.
    for key in expected.keys() | actual.keys():
        assert actual.get(key) == expected.get(key), f"field {key!r}"


# Selected behaviours from the same files, named explicitly so a failure says what broke.


def test_002_soft_line_breaks_are_joined() -> None:
    s = parse_file(fixture(2))
    assert isinstance(s, Statement)
    first = s.segments[0].paragraphs[0]
    assert first.startswith(
        "Pani Minister! Wysoka Izbo! Wczoraj premier Donald Tusk, broniąc swojego stołka,"
    )
    assert "\n" not in first and "\r" not in first


def test_002_stenographer_remarks_removed_and_punctuation_fixed() -> None:
    s = parse_file(fixture(2))
    assert isinstance(s, Statement)
    seg = s.segments[0]
    assert "stoją konkretni ludzie, osoby wymagające" in seg.paragraphs[1]
    assert seg.paragraphs[2].endswith("Dziękuję.")
    assert [(i.speaker, i.text) for i in seg.interjections] == [(None, "Dzwonek"), (None, "Oklaski")]


def test_080_rapporteur_and_prints() -> None:
    s = parse_file(fixture(80))
    assert isinstance(s, Statement)
    assert s.rapporteur is True
    assert s.speaker_label == "Poseł Sprawozdawca Jarosław Wałęsa"
    assert s.agenda_item is not None
    assert s.agenda_item.number == 16
    assert s.agenda_item.prints == ["3138", "3329"]


def test_103_unspoken_text() -> None:
    s = parse_file(fixture(103))
    assert isinstance(s, Statement)
    assert s.unspoken is True
    assert s.speaker_label == "Poseł Marcin Józefaciuk"


def test_003_mp_interjections_are_attributed_to_the_mp() -> None:
    s = parse_file(fixture(3))
    assert isinstance(s, Statement)
    seg = s.segments[0]
    speakers = {i.speaker for i in seg.interjections}
    assert speakers == {"Poseł Lidia Czechak", "Poseł Wioletta Maria Kulpa"}
    assert not any("No w 2027 r. nie może." in p for p in seg.paragraphs)


def test_025_function_with_comma() -> None:
    s = parse_file(fixture(25))
    assert isinstance(s, Statement)
    assert s.speaker_label == "Wiceprezes Rady Ministrów, Minister Cyfryzacji Krzysztof Gawkowski"


def test_235_presiding_officer_words_are_not_attributed_to_the_minister() -> None:
    s = parse_file(fixture(235))
    assert isinstance(s, Statement)
    minister = "Sekretarz Stanu w Ministerstwie Energii Wojciech Wrochna"
    marshal = "Wicemarszałek Szymon Hołownia"
    assert [seg.speaker_label for seg in s.segments] == [minister, marshal] * 3 + [minister]
    minister_text = " ".join(p for seg in s.segments if seg.speaker_label == minister for p in seg.paragraphs)
    assert "Panie ministrze, ostatnie słowo." not in minister_text
    assert "Wspaniale. Bardzo się cieszę." not in minister_text


def test_000_day_overview_is_not_a_statement() -> None:
    assert isinstance(parse_file(fixture(0)), DayOverview)
