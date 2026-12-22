"""Split one speaker's paragraphs into overlapping search chunks. Pure functions, no database.

The contract is defined by tests/search/test_chunks.py.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

MAX_CHARS = 1500
OVERLAP_CHARS = 200

# Sentence-ending punctuation, optional closing quotes/brackets (Unicode right quotes/guillemets),
# and the whitespace after it. The transcripts use U+02DD on both sides of a quotation. The lookbehind keeps
# a long run of dots linear: a search starts only at its first character.
_SENTENCE_END = re.compile(r"(?<![.!?…])([.!?…]+)([\u201d\"\u00bb\u2019\u02dd'\)\]]*)(\s+)")
# Opening quotes/brackets/dashes (Polish low quote, guillemet, single quote, en/em dash) before a sentence.
_OPENING = frozenset("\u201e\"\u00ab\u2018\u02dd'([\u2013\u2014-")
# Only a number so far ("3.", "2.1.", "IV.") numbers the text after it. "do lat 3." does end a sentence.
_ITEM_NUMBER = re.compile(r"\W*(?:\d{1,3}(?:\.\d{1,3})*|[IVX]+)")

# Common Polish abbreviations that precede a name, number or title and do not end a sentence.
# "r." is handled separately: it can end a sentence before a capital.
_ABBREVIATIONS = frozenset(
    {
        # legal and parliamentary references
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
        # titles, ranks and honourifics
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
        "o",  # "ojciec"
        "ks",
        "abp",
        "bp",
        "kard",
        "św",
        "bł",
        "śp",
        # quantities, time, places and discourse
        "k",  # "koło"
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
    }
)


@dataclass(frozen=True)
class Chunk:
    start: int
    end: int
    text: str


def split_text(
    paragraphs: Sequence[str],
    *,
    max_chars: int = MAX_CHARS,
    overlap_chars: int = OVERLAP_CHARS,
) -> list[Chunk]:
    """Split joined paragraphs into literal slices of at most max_chars with sentence overlap."""
    if max_chars <= 0 or overlap_chars < 0 or overlap_chars >= max_chars:
        raise ValueError(
            f"invalid chunk sizes: max_chars={max_chars}, overlap_chars={overlap_chars} "
            "(need max_chars > 0 and 0 <= overlap_chars < max_chars)"
        )

    text = "\n".join(paragraphs)
    if not text.strip():
        return []
    if len(text) <= max_chars:
        return [Chunk(start=0, end=len(text), text=text)]

    # Break into sentence spans, then subdivide only sentences that exceed max_chars on their own.
    spans: list[tuple[int, int]] = []
    for start, end in _sentence_spans(text):
        if end - start <= max_chars:
            spans.append((start, end))
        else:
            spans.extend(_split_long_span(text, start, end, max_chars))

    return _pack_spans(text, spans, max_chars, overlap_chars)


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """Non-empty, whitespace-trimmed (start, end) spans of sentences in text."""
    spans: list[tuple[int, int]] = []
    pos = 0
    length = len(text)
    while pos < length:
        nl = text.find("\n", pos)
        line_end = length if nl == -1 else nl
        _sentences_in_line(text, pos, line_end, spans)
        if nl == -1:
            break
        pos = nl + 1
    return spans


def _sentences_in_line(text: str, line_start: int, line_end: int, out: list[tuple[int, int]]) -> None:
    """Append sentence spans found inside text[line_start:line_end] (which contains no newline)."""
    sent_start = line_start
    while sent_start < line_end and text[sent_start].isspace():
        sent_start += 1
    if sent_start == line_end:
        return

    for match in _SENTENCE_END.finditer(text, sent_start, line_end):
        ws_end = match.end(3)
        if ws_end >= line_end:
            break
        if _is_sentence_boundary(text, match, sent_start, line_end):
            out.append((sent_start, match.start(3)))
            sent_start = ws_end

    sent_end = line_end
    while sent_end > sent_start and text[sent_end - 1].isspace():
        sent_end -= 1
    if sent_end > sent_start:
        out.append((sent_start, sent_end))


def _is_sentence_boundary(text: str, match: re.Match[str], sent_start: int, line_end: int) -> bool:
    """Decide whether punctuation followed by whitespace ends a sentence rather than an abbreviation."""
    next_ch = _next_significant_char(text, match.end(3), line_end)
    if not next_ch or next_ch.islower():
        # In Polish a new sentence inside a paragraph does not start with a lowercase letter.
        return False

    punct = match.group(1)
    if punct != ".":
        # Exclamation marks, question marks and ellipses are not abbreviations.
        return True

    if _ITEM_NUMBER.fullmatch(text, sent_start, match.start(1)):
        return False
    word = _word_before(text, match.start(1), sent_start)
    if not word:
        return True
    if _is_initials(word):
        return False
    if len(word) == 1 and word.islower() and next_ch.isdigit():
        # Single-letter abbreviations like "r." before a number ("2023 r. 15 razy"), not before a capital.
        return False
    return word.lower() not in _ABBREVIATIONS


def _next_significant_char(text: str, pos: int, limit: int) -> str:
    while pos < limit and (text[pos] in _OPENING or text[pos].isspace()):
        pos += 1
    return text[pos] if pos < limit else ""


def _word_before(text: str, dot: int, limit: int) -> str:
    i = dot
    while i > limit and (text[i - 1].isalpha() or text[i - 1] == "."):
        i -= 1
    return text[i:dot].lstrip(".")


def _is_initials(word: str) -> bool:
    """Single-letter capital initials like 'J' or 'J.M' (dotted without a space)."""
    parts = word.split(".")
    return all(len(part) == 1 and part.isupper() for part in parts)


def _split_long_span(text: str, start: int, end: int, max_chars: int) -> list[tuple[int, int]]:
    """Cut a single sentence longer than max_chars at whitespace, or at max_chars inside a long word."""
    pieces: list[tuple[int, int]] = []
    pos = start
    while pos < end:
        if end - pos <= max_chars:
            pieces.append((pos, end))
            break
        # Look back from pos + max_chars (inclusive: a space right after max_chars keeps the whole word).
        cut = pos + max_chars
        while cut > pos and not text[cut].isspace():
            cut -= 1
        if cut == pos:
            # One word longer than max_chars: hard-cut at max_chars.
            pieces.append((pos, pos + max_chars))
            pos += max_chars
            continue
        piece_end = cut
        while piece_end > pos and text[piece_end - 1].isspace():
            piece_end -= 1
        pieces.append((pos, piece_end))
        pos = cut + 1
        while pos < end and text[pos].isspace():
            pos += 1
    return pieces


def _pack_spans(
    text: str,
    spans: list[tuple[int, int]],
    max_chars: int,
    overlap_chars: int,
) -> list[Chunk]:
    """Greedily pack spans into chunks, repeating whole trailing spans up to overlap_chars."""
    chunks: list[Chunk] = []
    first = 0
    must_include = 0
    count = len(spans)

    while must_include < count:
        last = must_include
        start_pos = spans[first][0]
        while last + 1 < count and spans[last + 1][1] - start_pos <= max_chars:
            last += 1

        chunk_start = spans[first][0]
        chunk_end = spans[last][1]
        chunks.append(Chunk(start=chunk_start, end=chunk_end, text=text[chunk_start:chunk_end]))

        next_new = last + 1
        if next_new == count:
            break

        next_first = next_new
        if overlap_chars > 0:
            next_end = spans[next_new][1]
            # Repeat at least the last span even if it exceeds overlap_chars, if the next span still fits.
            if next_end - spans[last][0] <= max_chars:
                next_first = last
                while next_first > first:
                    candidate = next_first - 1
                    candidate_start = spans[candidate][0]
                    if chunk_end - candidate_start > overlap_chars or next_end - candidate_start > max_chars:
                        break
                    next_first = candidate

        first = next_first
        must_include = next_new

    return chunks
