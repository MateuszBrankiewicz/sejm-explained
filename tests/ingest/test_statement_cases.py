"""Group 2: small synthetic examples for cases not covered by the downloaded statements."""

from datetime import date

import pytest

from sejm.ingest.statements import StatementParseError, parse_statement

from .helpers import page, parse_page

P = "<p>    {}</p>"


def paras(*texts: str) -> str:
    return "\n".join(P.format(t) for t in texts)


# --- agenda item and prints (druki) ---


@pytest.mark.parametrize(
    ("title", "prints"),
    [
        ("Sprawozdanie Komisji o projekcie ustawy o czymś (druk nr 123).", ["123"]),
        ("Sprawozdanie Komisji o projekcie ustawy o czymś (druki nr 3138 i 3329).", ["3138", "3329"]),
        ("Sprawozdanie Komisji o projektach ustaw (druki nr 1, 2 i 3).", ["1", "2", "3"]),
        ("Sprawozdanie Komisji o projekcie ustawy (druki nr 3138 i 3138-A).", ["3138", "3138-A"]),
        ("Sprawozdanie Komisji o projekcie ustawy (druk nr 123<sup>1</sup>).", ["123¹"]),
        ("Pytania w sprawach bieżących.", []),
    ],
)
def test_prints_from_agenda_title(title: str, prints: list[str]) -> None:
    s = parse_page(page(paras("Dziękuję."), agenda_title=title))
    assert s.agenda_item is not None
    assert s.agenda_item.title == title.replace("<sup>1</sup>", "¹")
    assert s.agenda_item.prints == prints


def test_multiline_agenda_title_is_joined() -> None:
    s = parse_page(page(paras("Dziękuję."), agenda_title="Sprawozdanie Komisji\r\no projekcie ustawy."))
    assert s.agenda_item is not None
    assert s.agenda_item.title == "Sprawozdanie Komisji o projekcie ustawy."


def test_no_agenda_item() -> None:
    s = parse_page(page(paras("Dziękuję."), agenda_heading=None))
    assert s.agenda_item is None


def title_only(title: str) -> str:
    """Agenda title with no numbered <h2 class="punkt"> heading, like "Oświadczenia." at the end of a day."""
    html = page(paras("Dziękuję."), agenda_heading=None)
    return html.replace("</h1>\r\n", f'</h1>\r\n<p class="punkt-tytul">\r\n{title}\r\n</p>\r\n', 1)


def test_agenda_title_without_number_is_kept() -> None:
    # FAILURE_ANALYSIS #6: 35 "Oświadczenia." statements (pos. 69, 2026-11-18) lost their agenda item.
    s = parse_page(title_only("Oświadczenia."))
    assert s.agenda_item is not None
    assert s.agenda_item.number is None
    assert s.agenda_item.title == "Oświadczenia."
    assert s.agenda_item.prints == []


def test_empty_agenda_title_without_number_is_no_agenda_item() -> None:
    # Statement 001 (secretary's announcements) has an empty <p class="punkt-tytul">.
    s = parse_page(title_only(""))
    assert s.agenda_item is None


# --- parentheses: interjections vs. content ---


def test_parenthesis_that_is_content_stays() -> None:
    s = parse_page(page(paras("Chodzi o ustawę (Dz. U. z 2024 r. poz. 1) i jej zmiany.")))
    assert s.segments[0].paragraphs == ["Chodzi o ustawę (Dz. U. z 2024 r. poz. 1) i jej zmiany."]
    assert s.segments[0].interjections == []


def test_voice_from_the_floor_has_no_speaker_but_keeps_text() -> None:
    s = parse_page(page(paras("To jest dobra ustawa. (Głos z sali: Nieprawda!) Dziękuję.")))
    seg = s.segments[0]
    assert seg.paragraphs == ["To jest dobra ustawa. Dziękuję."]
    assert [(i.speaker, i.text) for i in seg.interjections] == [(None, "Głos z sali: Nieprawda!")]


@pytest.mark.parametrize(
    "note", ["Wypowiedź poza mikrofonem", "Wypowiedź poza mikrofonem, dzwonek", "Gwar na sali, dzwonek"]
)
def test_other_stenographer_notes_are_interjections(note: str) -> None:
    s = parse_page(page(paras(f"Zdanie. ({note}) Dalej.")))
    assert s.segments[0].paragraphs == ["Zdanie. Dalej."]
    assert [(i.speaker, i.text) for i in s.segments[0].interjections] == [(None, note)]


@pytest.mark.parametrize(
    "content",
    [
        "Gwarancje dla rodzin, druk nr 12",
        "Brawurowo przeprowadzona akcja",
        "Oklaskiwany projekt",
        "Dzwonkowa sprawa",
    ],
)
def test_content_starting_like_a_stenographer_note_stays(content: str) -> None:
    s = parse_page(page(paras(f"Mamy ustawę ({content}) w Sejmie.")))
    assert s.segments[0].paragraphs == [f"Mamy ustawę ({content}) w Sejmie."]
    assert s.segments[0].interjections == []


@pytest.mark.parametrize("note", ["Oklaski", "Oklaski, dzwonek"])
def test_unclosed_stenographer_note_at_the_end_is_an_interjection(note: str) -> None:
    s = parse_page(page(paras(f"To jest żenujące (Dzwonek) - to widowisko. ({note}")))
    assert s.segments[0].paragraphs == ["To jest żenujące - to widowisko."]
    assert [(i.speaker, i.text) for i in s.segments[0].interjections] == [(None, "Dzwonek"), (None, note)]


@pytest.mark.parametrize("tail", ["(Oklaski Dziękuję bardzo.", "(Oklaskiwany", "(druk nr 12"])
def test_unclosed_parenthesis_never_removes_speech(tail: str) -> None:
    s = parse_page(page(paras(f"Mamy ustawę {tail}")))
    assert s.segments[0].paragraphs == [f"Mamy ustawę {tail}"]
    assert s.segments[0].interjections == []


def test_unclosed_heckle_in_a_paragraph_of_its_own_is_an_interjection() -> None:
    # sitting 48, 2025-12-19, statement 11
    s = parse_page(page(paras("Pierwsze zdanie.", "(Poseł Paweł Szrot: Nieprawda.!", "Drugie zdanie.")))
    seg = s.segments[0]
    assert seg.paragraphs == ["Pierwsze zdanie.", "Drugie zdanie."]
    assert [(i.speaker, i.text, i.paragraph) for i in seg.interjections] == [
        ("Poseł Paweł Szrot", "Nieprawda.!", 0)
    ]


@pytest.mark.parametrize(
    ("paragraph", "speaker", "text"),
    [
        # sitting 12, 2024-05-23, statement 47
        (
            "(Głos z sali: Panie marszałku, może pan zareagować?",
            None,
            "Głos z sali: Panie marszałku, może pan zareagować?",
        ),
        # sitting 6, 2024-02-21, statement 53: "..." before a small letter does not end the sentence
        (
            "(Poseł Kamila Gasiuk-Pihowicz: Proces legislacyjny podlega... ocenę Biura Legislacyjnego.",
            "Poseł Kamila Gasiuk-Pihowicz",
            "Proces legislacyjny podlega... ocenę Biura Legislacyjnego.",
        ),
    ],
)
def test_other_unclosed_heckles_in_a_paragraph_of_their_own(
    paragraph: str, speaker: str | None, text: str
) -> None:
    seg = parse_page(page(paras("Pierwsze zdanie.", paragraph, "Drugie zdanie."))).segments[0]
    assert seg.paragraphs == ["Pierwsze zdanie.", "Drugie zdanie."]
    assert [(i.speaker, i.text, i.paragraph) for i in seg.interjections] == [(speaker, text, 0)]


def test_played_recording_over_several_paragraphs_is_one_interjection() -> None:
    # sitting 30, 2025-03-05, statement 146
    label = "Poseł Jan Kowalski odtwarza nagranie z telefonu"
    seg = parse_page(
        page(
            paras(
                "Proszę.",
                f"({label}: Limit to 200 tys. zł. Chcemy 240.",
                "Kiedy (dokładnie)?",
                "Od stycznia...)",
                "Dobrze.",
            )
        )
    ).segments[0]
    assert seg.paragraphs == ["Proszę.", "Dobrze."]
    assert [(i.speaker, i.text, i.paragraph) for i in seg.interjections] == [
        (label, "Limit to 200 tys. zł. Chcemy 240. Kiedy (dokładnie)? Od stycznia...", 0)
    ]


@pytest.mark.parametrize(
    "paragraphs",
    [
        ("(Poseł Jan Kowalski odtwarza nagranie z telefonu: Raz. Dwa.", "Wracam do ustawy."),  # never closed
        ("(Poseł Jan Kowalski odtwarza nagranie z telefonu: Raz. Dwa.", "Wracam (krótko) do ustawy."),
        ("(Poseł Jan Kowalski odtwarza nagranie z telefonu: Raz. Dwa.", "Punkt a) i b) ustawy."),
        ("(Poseł Jan Kowalski: Raz. Dwa.", "Wracam do ustawy...)"),  # not a recording
    ],
)
def test_unclosed_recording_never_removes_speech(paragraphs: tuple[str, ...]) -> None:
    seg = parse_page(page(paras(*paragraphs))).segments[0]
    assert seg.paragraphs == list(paragraphs)
    assert seg.interjections == []


def test_unclosed_recording_does_not_swallow_the_next_speaker() -> None:
    recording = "(Poseł Jan Kowalski odtwarza nagranie z telefonu: Raz. Dwa."
    s = parse_page(page(paras(recording, "Marszałek:", "Dziękuję...)")))
    assert [seg.paragraphs for seg in s.segments] == [[recording], ["Dziękuję...)"]]


@pytest.mark.parametrize(
    "paragraph",
    [
        "(Poseł Jan Kowalski: Nieprawda. Wracam do ustawy.",  # the speaker may be going on
        "Mamy ustawę (Poseł Jan Kowalski: nie poparł jej",
        "(Ustawa: ważna",
    ],
)
def test_unclosed_heckle_never_removes_speech(paragraph: str) -> None:
    s = parse_page(page(paras(paragraph)))
    assert s.segments[0].paragraphs == [paragraph]
    assert s.segments[0].interjections == []


def test_footnote_with_bracket_inside_interjection() -> None:
    s = parse_page(page(paras("(Poseł Jan Kowalski: Art. 5<sup>a)</sup> jest zły.) Dalej.")))
    seg = s.segments[0]
    assert seg.paragraphs == ["Dalej."]
    assert [(i.speaker, i.text) for i in seg.interjections] == [
        ("Poseł Jan Kowalski", "Art. 5^{a⁾} jest zły.")
    ]


def test_female_mp_interjection() -> None:
    s = parse_page(page(paras("Pierwsze zdanie.", "(Posłanka Anna Nowak: Tak.)", "Drugie zdanie.")))
    seg = s.segments[0]
    assert seg.paragraphs == ["Pierwsze zdanie.", "Drugie zdanie."]
    assert [(i.speaker, i.text, i.paragraph) for i in seg.interjections] == [
        ("Posłanka Anna Nowak", "Tak.", 0)
    ]


def test_inline_interjection_position_is_its_paragraph() -> None:
    s = parse_page(page(paras("Pierwszy akapit.", "Drugi (Oklaski) akapit.")))
    assert [(i.text, i.paragraph) for i in s.segments[0].interjections] == [("Oklaski", 1)]
    assert s.segments[0].paragraphs[1] == "Drugi akapit."


def test_nested_parenthesis_inside_interjection() -> None:
    s = parse_page(page(paras("Zdanie. (Poseł Jan Nowak: To (jak zwykle) nieprawda.) Dalej.")))
    seg = s.segments[0]
    assert seg.paragraphs == ["Zdanie. Dalej."]
    assert [(i.speaker, i.text) for i in seg.interjections] == [
        ("Poseł Jan Nowak", "To (jak zwykle) nieprawda.")
    ]


def test_interjection_spanning_lines() -> None:
    s = parse_page(
        page(paras("Zdanie.", "(Poseł Jan Nowak: Pani minister, bo zmniejszono \r\nliczbę godzin...)"))
    )
    assert s.segments[0].interjections[0].text == "Pani minister, bo zmniejszono liczbę godzin..."


# --- text normalization ---


def test_html_entities_are_decoded() -> None:
    s = parse_page(page(paras("Wystawa &quot;Barwy&quot;&nbsp;i &#8222;cytat&#8221; &amp; reszta.")))
    assert s.segments[0].paragraphs == ['Wystawa "Barwy" i „cytat” & reszta.']


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Ośrodek miał 2 m<SUP>2</SUP>. Dzisiaj nie.", "Ośrodek miał 2 m². Dzisiaj nie."),
        ("Emisje CO<sub>2</sub> spadły.", "Emisje CO₂ spadły."),
        ("Gęstość w kg/m<sup>-3</sup>.", "Gęstość w kg/m⁻³."),
        ('Pole 2 m<sup class="x">2</sup>.', "Pole 2 m²."),
        ("Jon Ca<sup>2+</sup> i H<sub>2</sub>O.", "Jon Ca²⁺ i H₂O."),
        ("Przypis do ustawy<sup>a)</sup> jest tu.", "Przypis do ustawy^{a⁾} jest tu."),
        ("Zob.<sup>pkt 1  lit. a</sup> dalej.", "Zob.^{pkt 1 lit. a} dalej."),
        ("Uwaga<sup>uwaga {x}</sup> koniec.", "Uwaga^{uwaga ⁽x⁾} koniec."),
        ("Wzór x<sup>2</sup><sup>3</sup>.", "Wzór x²³."),
        ("Pusty<sup> </sup> indeks i <sub></sub> też.", "Pusty indeks i też."),
        # sitting 18, 2024-09-26, statement 286: the only space between two words is inside the tag
        ("7% światowej emisji<SUB> \n</SUB>tego CO<SUB>2</SUB>.", "7% światowej emisji tego CO₂."),
        ("Zwykły <b>pogrubiony</b> tekst.", "Zwykły pogrubiony tekst."),
    ],
)
def test_inline_tags(source: str, expected: str) -> None:
    s = parse_page(page(paras(source)))
    assert s.segments[0].paragraphs == [expected]


def test_whitespace_is_normalized() -> None:
    s = parse_page(page(paras("Dużo   spacji\r\n   i łamanie  linii .")))
    assert s.segments[0].paragraphs == ["Dużo spacji i łamanie linii ."]


def test_empty_paragraph_is_dropped() -> None:
    s = parse_page(page(paras("Pierwszy.", "   ", "Drugi.")))
    assert s.segments[0].paragraphs == ["Pierwszy.", "Drugi."]


# --- segments (who is speaking) ---


def test_marshal_then_other_mp_creates_segments() -> None:
    html = page(
        paras(
            "Moja wypowiedź.",
            "Marszałek Szymon Hołownia:",
            "Proszę pana posła Nowaka.",
            "Poseł Jan Nowak:",
            "Krótko.",
        )
    )
    s = parse_page(html)
    assert [(seg.speaker_label, seg.paragraphs) for seg in s.segments] == [
        ("Poseł Jan Kowalski", ["Moja wypowiedź."]),
        ("Marszałek Szymon Hołownia", ["Proszę pana posła Nowaka."]),
        ("Poseł Jan Nowak", ["Krótko."]),
    ]


def test_paragraph_ending_with_colon_is_not_a_speaker_label() -> None:
    html = page(
        paras("Informuję, że dziś odbędą się posiedzenia Komisji:", "- Finansów Publicznych - godz. 12,")
    )
    s = parse_page(html)
    assert len(s.segments) == 1
    assert s.segments[0].paragraphs[0] == "Informuję, że dziś odbędą się posiedzenia Komisji:"


def test_short_sentence_with_colon_is_not_a_speaker_label() -> None:
    s = parse_page(page(paras("Panie Marszałku! Mam pytanie:", "Kiedy?")))
    assert len(s.segments) == 1


def test_unspoken_rapporteur_label() -> None:
    s = parse_page(page(paras("Tekst."), speaker="Poseł Sprawozdawca Jan Kowalski (tekst niewygłoszony)"))
    assert (s.speaker_label, s.rapporteur, s.unspoken) == ("Poseł Sprawozdawca Jan Kowalski", True, True)
    assert s.segments[0].speaker_label == "Poseł Sprawozdawca Jan Kowalski"


# --- metadata and errors ---


def test_metadata_and_source_url() -> None:
    s = parse_page(page(paras("Tekst.")), num=42)
    assert (s.term, s.sitting, s.sitting_day, s.date, s.num) == (10, 69, 2, date(2026, 11, 18), 42)
    assert s.source_url == "https://api.sejm.gov.pl/sejm/term10/proceedings/69/2026-11-18/transcripts/42"


def test_lf_line_endings_work_too() -> None:
    s = parse_page(page(paras("Tekst\r\nw dwóch liniach.")).replace("\r\n", "\n"))
    assert s.segments[0].paragraphs == ["Tekst w dwóch liniach."]


def test_missing_przebieg_link_still_parses() -> None:
    s = parse_page(page(paras("Tekst."), overview_link=False))
    assert s.segments[0].paragraphs == ["Tekst."]


def test_missing_h1_is_an_error() -> None:
    with pytest.raises(StatementParseError):
        parse_page(page(paras("Tekst."), h1=""))


def test_malformed_date_in_h1_is_an_error() -> None:
    with pytest.raises(StatementParseError):
        parse_page(page(paras("Tekst."), h1="10. kadencja,  69. posiedzenie, 2. dzień (2026/11/18)"))


def test_date_in_h1_different_from_requested_day_is_an_error() -> None:
    html = page(paras("Tekst."), h1="10. kadencja,  69. posiedzenie, 2. dzień (19-11-2026)")
    with pytest.raises(StatementParseError):
        parse_statement(html, term=10, sitting=69, day=date(2026, 11, 18), num=2)


def test_sitting_in_h1_different_from_requested_is_an_error() -> None:
    html = page(paras("Tekst."), h1="10. kadencja,  70. posiedzenie, 2. dzień (18-11-2026)")
    with pytest.raises(StatementParseError):
        parse_statement(html, term=10, sitting=69, day=date(2026, 11, 18), num=2)


def test_wrong_term_in_h1_is_ignored() -> None:
    """All 719 pages of sitting 11 say "11. kadencja"; the sitting and the date are right."""
    html = page(paras("Tekst."), h1="11. kadencja,  11. posiedzenie, 3. dzień (15-05-2024)")
    statement = parse_statement(html, term=10, sitting=11, day=date(2024, 5, 15), num=2)
    assert (statement.term, statement.sitting, statement.sitting_day) == (10, 11, 3)
    assert statement.source_url.endswith("/term10/proceedings/11/2024-05-15/transcripts/2")


def test_not_html_at_all_is_an_error() -> None:
    with pytest.raises(StatementParseError):
        parse_page('{"error": "not found"}')
