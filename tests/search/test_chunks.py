"""Splitting one speaker's text into search chunks. Pure functions, no database.

Contract under test (sejm.search.chunks):
- MAX_CHARS = 1500, OVERLAP_CHARS = 200; Chunk(start, end, text) is a frozen dataclass
- split_text(paragraphs, *, max_chars=MAX_CHARS, overlap_chars=OVERLAP_CHARS) -> list[Chunk]
    - the text is "\\n".join(paragraphs); chunk.text is always the literal slice text[start:end], because
      quotes shown to the user are checked against the source
    - a text of at most max_chars is exactly one chunk, unchanged; no text gives []
    - no chunk is longer than max_chars; chunks are in order and only whitespace may be left out
    - every chunk adds text the previous ones do not have; the same input gives the same result
    - a chunk is filled with whole sentences for as long as the next one fits; the end of a paragraph is
      the end of a sentence, with or without a full stop
    - "art.", "ust.", "prof.", initials and other common abbreviations do not end a sentence
    - only a sentence longer than max_chars is cut inside: at a space, and at max_chars when a single word
      is longer than that
    - the next chunk begins with the last whole sentences of the previous one, as many as fit in
      overlap_chars, and at least one even if it is longer; when the next sentence would then not fit in
      max_chars, with as many as do fit, possibly none. overlap_chars = 0 means no overlap at all
    - ValueError when max_chars <= 0, overlap_chars < 0 or overlap_chars >= max_chars

Left open on purpose (only the general properties are checked): whether whitespace between two chunks belongs
to one of them, how the pieces of an over-long sentence overlap or share a chunk with their neighbours,
whether a text of whitespace only gives a chunk, and "r." before a capital letter (it can end a sentence).
"""

import dataclasses
import random
import time
from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path

import pytest

from sejm.ingest.statements import Statement
from sejm.search.chunks import MAX_CHARS, OVERLAP_CHARS, Chunk, split_text

from ..ingest.helpers import STATEMENT_FILES, parse_file

RAW_DIR = Path(__file__).parent.parent.parent / "data" / "raw"
RAW_FILES = sorted(RAW_DIR.glob("term*/proceedings/*/*/transcripts/*.html")) if RAW_DIR.exists() else []


# --- properties of every result ---


def check_word_cut(text: str, at: int, max_chars: int) -> None:
    """A boundary inside a word is allowed only when the word alone is longer than max_chars."""
    if at in (0, len(text)) or text[at - 1].isspace() or text[at].isspace():
        return
    start = max(text.rfind(" ", 0, at), text.rfind("\n", 0, at)) + 1
    ends = [i for i in (text.find(" ", at), text.find("\n", at)) if i != -1]
    word = text[start : min(ends, default=len(text))]
    assert len(word) > max_chars, f"cut inside the word {word!r}"


def check_properties(paragraphs: Sequence[str], chunks: list[Chunk], max_chars: int) -> None:
    """What must hold for any text, whatever its sentences are."""
    text = "\n".join(paragraphs)
    if not text:
        assert chunks == []
        return
    if text.strip() and len(text) <= max_chars:
        assert chunks == [Chunk(start=0, end=len(text), text=text)]
    covered = 0
    for c in chunks:
        assert 0 <= c.start < c.end <= len(text)
        assert c.text == text[c.start : c.end], "not a literal quote"
        assert len(c.text) <= max_chars
        assert not text[covered : c.start].strip(), f"text left out before {c.start}"
        if text.strip():
            assert text[covered : c.end].strip(), f"nothing new in the chunk {c.start}-{c.end}"
        check_word_cut(text, c.start, max_chars)
        check_word_cut(text, c.end, max_chars)
        covered = c.end
    assert not text[covered:].strip(), "text left out at the end"
    for a, b in pairwise(chunks):
        assert a.start <= b.start and a.end < b.end, "chunks out of order"


def split_and_check(paragraphs: Sequence[str], max_chars: int, overlap_chars: int) -> list[Chunk]:
    before = list(paragraphs)
    chunks = split_text(paragraphs, max_chars=max_chars, overlap_chars=overlap_chars)
    check_properties(paragraphs, chunks, max_chars)
    assert split_text(paragraphs, max_chars=max_chars, overlap_chars=overlap_chars) == chunks
    assert list(paragraphs) == before
    return chunks


def texts(paragraphs: Sequence[str], max_chars: int, overlap_chars: int) -> list[str]:
    """Chunk texts without surrounding whitespace: the contract does not say which chunk it belongs to."""
    return [c.text.strip() for c in split_and_check(paragraphs, max_chars, overlap_chars)]


# --- generated texts whose sentences are known ---

# No abbreviation and no word that could be one; short ones too: "tak." does end a sentence.
WORDS = ["ustawa", "projekt", "komisja", "tak", "nas", "budżet", "głosowanie", "żeby", "świadczenie", "to"]


def sentence(rng: random.Random, words: int) -> str:
    text = " ".join(rng.choice(WORDS) for _ in range(words))
    return text[0].upper() + text[1:] + rng.choice([".", ".", "!", "?"])


def known_text(rng: random.Random) -> tuple[list[str], list[tuple[int, int]]]:
    """Random paragraphs and the (start, end) of each of their sentences in the joined text."""
    paragraphs: list[str] = []
    spans: list[tuple[int, int]] = []
    at = 0
    for _ in range(rng.randint(1, 6)):
        sentences = [sentence(rng, rng.randint(1, 12)) for _ in range(rng.randint(1, 7))]
        if rng.random() < 0.3:
            sentences[-1] = sentences[-1][:-1]  # a paragraph without a full stop at the end
        for s in sentences:
            spans.append((at, at + len(s)))
            at += len(s) + 1  # a space, or the newline after the last sentence
        paragraphs.append(" ".join(sentences))
    return paragraphs, spans


def test_general_properties_on_generated_texts_of_every_size() -> None:
    for seed in range(150):
        rng = random.Random(seed)
        paragraphs, _ = known_text(rng)
        size = len("\n".join(paragraphs))
        for max_chars in {1, 2, 7, 20, 60, 150, size - 1, size, size + 1}:
            if max_chars > 0:
                for overlap in {0, max_chars // 5, max_chars - 1}:
                    split_and_check(paragraphs, max_chars, overlap)


def test_general_properties_on_random_characters() -> None:
    # runs of spaces and punctuation, no-break spaces, empty paragraphs, characters outside the BMP
    alphabet = "aaabcżŁŚ15.  .!?,…-()„”\n\t\u00a0😀"
    for seed in range(1500):
        rng = random.Random(seed)
        paragraphs = ["".join(rng.choices(alphabet, k=rng.randint(0, 60))) for _ in range(rng.randint(0, 5))]
        max_chars = rng.randint(1, 80)
        split_and_check(paragraphs, max_chars, rng.randrange(max_chars))


def test_chunks_are_filled_with_whole_sentences_and_overlap_by_whole_sentences() -> None:
    splits = overlaps = 0
    for seed in range(300):
        rng = random.Random(seed)
        paragraphs, spans = known_text(rng)
        starts, ends = [s for s, _ in spans], [e for _, e in spans]
        text = "\n".join(paragraphs)
        longest = max(e - s for s, e in spans)
        max_chars = rng.randint(longest + 1, 2 * longest + 60)
        overlap = rng.randint(1, max_chars - 1)

        ranges: list[tuple[int, int]] = []  # first and last sentence of each chunk
        for c in split_and_check(paragraphs, max_chars, overlap):
            start = c.end - len(text[c.start : c.end].lstrip())
            end = c.start + len(text[c.start : c.end].rstrip())
            assert start in starts and end in ends, f"cut inside a sentence: {c.text!r}"
            ranges.append((starts.index(start), ends.index(end)))

        for (first, last), (next_first, _) in pairwise(ranges):
            splits += 1
            new = last + 1  # the first sentence the next chunk adds
            # "+ 1": the splitter may count the separator after a sentence as a part of it
            assert ends[new] - starts[first] + 1 > max_chars, "the next sentence would have fit"
            repeated = new - next_first
            if repeated == 0:
                assert ends[new] - starts[last] + 1 > max_chars, "an overlap of one sentence would have fit"
            else:
                overlaps += 1
            if repeated > 1:
                assert ends[last] - starts[next_first] <= overlap, "overlap longer than overlap_chars"
    assert splits > 300 and overlaps > 100  # the generated texts do exercise the rules


def test_only_the_sentence_longer_than_max_chars_is_cut_inside() -> None:
    for seed in range(200):
        rng = random.Random(seed)
        paragraphs, spans = known_text(rng)
        lengths = sorted(e - s for s, e in spans)
        max_chars = max(2, lengths[len(lengths) // 2] + 1)  # about half of the sentences are too long
        for c in split_and_check(paragraphs, max_chars, max_chars // 4):
            for s, e in spans:
                if e - s <= max_chars:
                    end = c.start + len(c.text.rstrip())
                    start = c.end - len(c.text.lstrip())
                    assert not s < start < e and not s < end < e, f"cut inside {s}-{e}: {c}"


# --- one chunk, no chunk ---


def test_default_sizes() -> None:
    assert (MAX_CHARS, OVERLAP_CHARS) == (1500, 200)
    paragraphs = [" ".join(sentence(random.Random(i), 12) for i in range(100))]

    chunks = split_text(paragraphs)

    assert len(chunks) > 1
    assert chunks == split_text(paragraphs, max_chars=1500, overlap_chars=200)


def test_chunk_is_immutable() -> None:
    chunk = Chunk(start=0, end=3, text="Tak")
    with pytest.raises(dataclasses.FrozenInstanceError):
        chunk.start = 1  # pyright: ignore[reportAttributeAccessIssue]


def test_short_text_is_one_chunk_with_all_paragraphs() -> None:
    paragraphs = ["Panie Marszałku! Wysoka Izbo!", "Dziękuję bardzo."]
    text = "Panie Marszałku! Wysoka Izbo!\nDziękuję bardzo."

    assert split_text(paragraphs) == [Chunk(start=0, end=len(text), text=text)]
    assert split_text(tuple(paragraphs)) == [Chunk(start=0, end=len(text), text=text)]


@pytest.mark.parametrize("paragraphs", [[], [""]])
def test_no_text_gives_no_chunks(paragraphs: list[str]) -> None:
    assert split_text(paragraphs) == []


def test_text_of_exactly_max_chars_is_one_chunk_and_one_more_character_is_two() -> None:
    paragraphs = ["Pierwsze zdanie tutaj.", "Drugie zdanie tutaj."]
    text = "\n".join(paragraphs)

    assert split_text(paragraphs, max_chars=len(text), overlap_chars=5) == [Chunk(0, len(text), text)]
    assert texts(paragraphs, len(text) - 1, 5) == paragraphs


def test_text_that_fits_is_not_changed_even_around_the_edges() -> None:
    text = " Pierwsze zdanie.  Drugie zdanie. "

    for max_chars in (len(text), len(text) + 1):
        assert split_text([text], max_chars=max_chars, overlap_chars=5) == [Chunk(0, len(text), text)]


# --- cuts between sentences ---


def test_cut_between_sentences() -> None:
    text = "Zróbmy to dzisiaj. Czy ktoś jest przeciw? Nie widzę nikogo! Dziękuję wszystkim."

    # no two neighbours fit in 28 characters together, so there is no overlap either
    assert texts([text], 28, 5) == [
        "Zróbmy to dzisiaj.",
        "Czy ktoś jest przeciw?",
        "Nie widzę nikogo!",
        "Dziękuję wszystkim.",
    ]


def test_short_last_word_does_not_make_an_abbreviation() -> None:
    text = "Prosimy państwa o to. Koalicja mówi nam tak. Zabrakło tam wielu z nas. Dziękuję bardzo."

    assert texts([text], 30, 5) == [
        "Prosimy państwa o to.",
        "Koalicja mówi nam tak.",
        "Zabrakło tam wielu z nas.",
        "Dziękuję bardzo.",
    ]


def test_paragraph_end_is_a_sentence_end_without_a_full_stop() -> None:
    paragraphs = ["Po pierwsze, budżet", "po drugie, zdrowie", "Na podstawie art.", "Koniec listy spraw"]

    assert texts(paragraphs, 25, 5) == paragraphs


def test_one_chunk_can_hold_several_paragraphs() -> None:
    paragraphs = ["Pierwszy akapit.", "Drugi akapit.", "Trzeci akapit jest wyraźnie dłuższy niż inne."]

    assert texts(paragraphs, 50, 5) == ["Pierwszy akapit.\nDrugi akapit.", paragraphs[2]]


@pytest.mark.parametrize(
    "abbreviated",
    [
        "Zgodnie z art. 5 ustawy tak być musi.",
        "Mówi o tym art. 12 ust. 3 tej ustawy.",
        "Chodzi o pkt 7 oraz druk nr 3138 z listy.",
        "Pytała o to dr Nowak oraz dr. Zielińskiego.",
        "Badania prof. Wiśniewskiej to potwierdzają.",
        "Dotyczy to m.in. Warszawy oraz Krakowa.",
        "Wyjechało wtedy 300 tys. Polaków za granicę.",
        "Od 2024 r. rząd nie zrobił niczego więcej.",
        "Umowa z 5 maja 2023 r. 15 razy zmieniana wygasła.",
        "Głos zabierze teraz J. Kowalski z komisji.",
        "Autorem jest J. M. Nowakowski z komisji.",
        # also frequent in the transcripts before a capital letter or a number
        "Kosztuje to ok. 500 mln zł każdego roku.",
        "Wracamy tutaj o godz. 15 po przerwie.",
        "Miasta, np. Gdynia, czekają na pieniądze.",
        "To jest tzw. Polski Ład w praktyce.",
        "Szpital św. Jana czeka na pieniądze.",
        "Pamiętamy, co mówił gen. Kowalski w maju.",
        "Zginął wtedy ks. Popiełuszko, kapelan.",
    ],
)
def test_abbreviations_and_initials_do_not_end_a_sentence(abbreviated: str) -> None:
    before, after = "Dziękuję.", "Proszę o poparcie."
    text = f"{before} {abbreviated} {after}"
    start = len(before) + 1
    end = start + len(abbreviated)

    # every size from "the sentence just fits" to "everything but one character fits"
    for max_chars in range(len(abbreviated), len(text)):
        for overlap in (1, max_chars // 2):
            chunks = split_and_check([text], max_chars, overlap)
            assert len(chunks) > 1
            for c in chunks:
                first = c.end - len(c.text.lstrip())
                last = c.start + len(c.text.rstrip())
                assert not start < first < end, f"{max_chars}: chunk begins with {c.text!r}"
                assert not start < last < end, f"{max_chars}: chunk ends with {c.text!r}"


# Each stands before a name or a number in the transcripts, never at the end of a sentence there.
ABBREVIATIONS = [
    "art",
    "ust",
    "pkt",
    "poz",
    "rozdz",
    "sygn",
    "zał",
    "dz",
    "urz",
    "nr",
    "tzw",
    "tzn",
    "tj",
    "ds",
    "ws",
    "dot",
    "pn",
    "pt",
    "wg",
    "zob",
    "str",
    "przyp",
    "prof",
    "dr",
    "hab",
    "mgr",
    "inż",
    "mec",
    "red",
    "dyr",
    "przew",
    "gen",
    "płk",
    "ppłk",
    "mjr",
    "kpt",
    "ppor",
    "por",
    "rtm",
    "adm",
    "sierż",
    "kpr",
    "bryg",
    "insp",
    "nadinsp",
    "med",
    "ks",
    "abp",
    "bp",
    "kard",
    "św",
    "bł",
    "śp",
    "o",
    "k",
    "tys",
    "ok",
    "godz",
    "dn",
    "ur",
    "zm",
    "np",
    "m.in",
    "m.st",
    "p.o",
    "im",
    "ul",
    "al",
    "pl",
    "os",
]


@pytest.mark.parametrize("abbreviation", ABBREVIATIONS)
def test_every_known_abbreviation_does_not_end_a_sentence(abbreviation: str) -> None:
    for following in ("Kowalska", "15", "„Kowalska”", "(Kowalska)", "˝Kowalska˝"):
        sentence = f"Mówiła {abbreviation}. {following} w tej sprawie."

        assert texts([f"Dziękuję. {sentence} Tak."], len(sentence), 0) == ["Dziękuję.", sentence, "Tak."]


@pytest.mark.parametrize("number", ["3.", "12.", "- 3.", "(3.", "2.1.", "IV."])
def test_number_of_a_list_item_stays_with_its_text(number: str) -> None:
    # review 2026-12-22: 62 chunk boundaries fell between "3." and the question it numbers
    item = f"{number} Czy ministerstwo przewiduje ocenę skutków?"

    assert texts(["Dziękuję bardzo.", item, "Tak."], len(item), 0) == ["Dziękuję bardzo.", item, "Tak."]
    assert texts([f"Dziękuję bardzo. {item} Tak."], len(item), 0) == ["Dziękuję bardzo.", item, "Tak."]


def test_number_at_the_end_of_a_longer_sentence_ends_it() -> None:
    assert texts(["Dotyczy to dzieci do lat 3. Bo tak stanowi ustawa."], 30, 0) == [
        "Dotyczy to dzieci do lat 3.",
        "Bo tak stanowi ustawa.",
    ]


@pytest.mark.parametrize(
    "closing", ["”", '"', "»", "\u2019", ")", "]", "˝"]
)  # "˝" is what the transcripts use
@pytest.mark.parametrize("end", [".", "?", "!", "…"])
def test_sentence_can_end_with_a_closing_quote_or_bracket(end: str, closing: str) -> None:
    first, second = f"Powiedział: tak jest{end}{closing}", "Tak to się wszystko wczoraj skończyło."

    assert texts([f"{first} {second}"], 40, 0) == [first, second]


@pytest.mark.parametrize("opening", ["„", '"', "«", "(", "[", "\u2013 ", "- ", "˝"])
def test_opening_quote_does_not_hide_a_lowercase_continuation(opening: str) -> None:
    sentence = f"Pytał, co dalej? {opening}wołał z ławy poselskiej."

    assert texts([f"Dziękuję. {sentence} Tak."], len(sentence), 0) == ["Dziękuję.", sentence, "Tak."]


def test_long_run_of_dots_takes_linear_time() -> None:
    started = time.perf_counter()
    split_and_check(["." * 40_000], MAX_CHARS, OVERLAP_CHARS)

    assert time.perf_counter() - started < 5  # it took 60 s when every dot started a new search


# --- overlap ---

A = "Alfa " + "a" * 14 + "."  # 20 characters each
B = "Beta " + "b" * 14 + "."
C = "Gama " + "c" * 14 + "."
D = "Delta " + "d" * 13 + "."
E = "Epsilon " + "e" * 11 + "."


def test_overlap_repeats_as_many_whole_sentences_as_fit_in_overlap_chars() -> None:
    paragraphs = [f"{A} {B} {C} {D} {E}"]

    # 90 characters hold four sentences (83); 50 hold two (41), 30 only one
    assert texts(paragraphs, 90, 50) == [f"{A} {B} {C} {D}", f"{C} {D} {E}"]
    assert texts(paragraphs, 90, 30) == [f"{A} {B} {C} {D}", f"{D} {E}"]


def test_overlap_can_cross_a_paragraph_boundary() -> None:
    assert texts([f"{A} {B}", C, f"{D} {E}"], 90, 50) == [f"{A} {B}\n{C}\n{D}", f"{C}\n{D} {E}"]


def test_last_sentence_longer_than_overlap_chars_is_repeated_whole() -> None:
    assert texts([f"{A} {B} {C}"], 50, 5) == [f"{A} {B}", f"{B} {C}"]


def test_zero_overlap_repeats_nothing() -> None:
    assert texts([f"{A} {B} {C} {D}"], 50, 0) == [f"{A} {B}", f"{C} {D}"]


def test_overlap_is_shortened_when_the_next_sentence_would_not_fit() -> None:
    long = "Zeta " + "z" * 54 + "."  # 60 characters: fits in 90 with one repeated sentence, not with two

    assert texts([f"{A} {B} {C} {D} {long}"], 90, 50) == [f"{A} {B} {C} {D}", f"{D} {long}"]


def test_overlap_is_dropped_when_the_next_sentence_would_not_fit() -> None:
    long = "Zeta " + "z" * 74 + "."  # 80 characters: does not fit in 90 with any other sentence

    assert texts([f"{A} {B} {C} {D} {long}"], 90, 50) == [f"{A} {B} {C} {D}", long]


def test_repeated_sentences_keep_their_own_positions() -> None:
    paragraphs = [" ".join(["Dziękuję bardzo."] * 10)]  # 16 characters each

    chunks = split_and_check(paragraphs, 40, 20)

    assert [c.text.strip() for c in chunks] == ["Dziękuję bardzo. Dziękuję bardzo."] * 9


# --- a sentence longer than max_chars ---


def test_sentence_longer_than_max_chars_is_cut_at_spaces() -> None:
    words = [f"słowo{i:03d}" for i in range(100)]
    text = " ".join(words) + "."  # 900 characters, no sentence end inside

    chunks = split_and_check([text], 100, 20)

    for c in chunks:
        assert all(word.rstrip(".") in words for word in c.text.split())  # whole words only
    assert 9 <= len(chunks) <= 20  # chunks are used, not one word each


def test_long_sentence_between_short_ones_loses_nothing() -> None:
    long = "Zdanie " + "bardzo " * 20 + "długie."

    chunks = split_and_check([f"{A} {long} {B}"], 60, 25)

    assert chunks[0].text.startswith(A)
    assert chunks[-1].text.rstrip().endswith(B)


def test_word_longer_than_max_chars_is_cut_at_max_chars() -> None:
    assert split_and_check(["abcdefghijklmnopqrstuvwxy"], 10, 3) == [
        Chunk(0, 10, "abcdefghij"),
        Chunk(10, 20, "klmnopqrst"),
        Chunk(20, 25, "uvwxy"),
    ]


# --- arguments ---


@pytest.mark.parametrize(("max_chars", "overlap_chars"), [(0, 0), (-1, 0), (100, -1), (100, 100), (100, 101)])
@pytest.mark.parametrize("paragraphs", [[], ["Krótko."], ["Długi tekst. " * 50]])
def test_wrong_sizes_are_an_error_for_any_text(
    paragraphs: list[str], max_chars: int, overlap_chars: int
) -> None:
    with pytest.raises(ValueError):
        split_text(paragraphs, max_chars=max_chars, overlap_chars=overlap_chars)


def test_largest_allowed_overlap_is_accepted() -> None:
    split_and_check(["Pierwsze zdanie. Drugie zdanie. Trzecie zdanie."], 20, 19)


# --- real statements ---


def check_statement(statement: Statement) -> None:
    for segment in statement.segments:
        split_and_check(segment.paragraphs, MAX_CHARS, OVERLAP_CHARS)
        split_and_check(segment.paragraphs, 300, 60)


@pytest.mark.parametrize("path", STATEMENT_FILES, ids=lambda p: p.stem[-3:])
def test_properties_on_fixtures(path: Path) -> None:
    statement = parse_file(path)
    if isinstance(statement, Statement):
        check_statement(statement)


@pytest.mark.slow
@pytest.mark.skipif(not RAW_FILES, reason="no downloaded statements in data/raw (run the ingest first)")
def test_properties_on_all_downloaded_statements() -> None:
    failures: list[str] = []
    for path in RAW_FILES:
        statement = parse_file(path)
        if not isinstance(statement, Statement):
            continue
        try:
            check_statement(statement)
        except AssertionError as e:
            failures.append(f"{path.relative_to(RAW_DIR)}: {e}")
    assert not failures, f"{len(failures)} of {len(RAW_FILES)}:\n" + "\n".join(failures[:20])
