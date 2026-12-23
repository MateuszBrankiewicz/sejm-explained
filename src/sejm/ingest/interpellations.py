"""Interpellations into the raw cache, and HTML parser for question and reply bodies.

The contract is defined by tests/ingest/test_interpellations.py.
"""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

from sejm.ingest.client import ApiError, SejmClient
from sejm.ingest.statements import format_script
from sejm.jsontypes import JSON

log = logging.getLogger(__name__)

_WARSAW = ZoneInfo("Europe/Warsaw")
_WS = re.compile(r"\s+")
_H1_NUM = re.compile(r"\bnr\s+(\d+)\b")
_SAFE_KEY = re.compile(r"^[^/\\?#\s]+$")

_HEADER_CLASSES = frozenset({"int-recipient", "int-title", "intAuthor", "intDateTresc", "intDate"})
_IGNORE_TAGS = frozenset({"head", "title", "script", "style"})
_BLOCK_TAGS = frozenset(
    {"p", "div", "ol", "ul", "li", "table", "caption", "h1", "h2", "h3", "h4", "h5", "h6"}
    | {"blockquote", "hr", "dl", "dt", "dd", "section", "article", "pre"}
)
_CELL_BREAK_TAGS = _BLOCK_TAGS | {"br"}


class InterpellationParseError(ValueError):
    """The body HTML lacks the expected <h1> heading or names another interpellation."""


@dataclass(frozen=True)
class InterpellationsFetch:
    listed: int
    bodies: int
    replies: int
    failed: list[str]


def fetch_interpellations(client: SejmClient, term: int) -> InterpellationsFetch:
    """Download the interpellations list (always fresh) and HTML bodies, newest interpellation first."""
    list_path = f"term{term}/interpellations"
    raw_entries = client.get_list(list_path)

    valid: list[tuple[int, dict[str, JSON]]] = []
    for entry in raw_entries:
        num = entry.get("num") if isinstance(entry, dict) else None
        if isinstance(entry, dict) and isinstance(num, int) and not isinstance(num, bool) and num > 0:
            valid.append((num, entry))
        else:
            log.warning("term %d: skipping malformed interpellation entry %r", term, entry)

    valid.sort(key=lambda pair: pair[0], reverse=True)

    bodies = 0
    replies = 0
    failed: list[str] = []
    for num, entry in valid:
        check = partial(parse_body, num=num)
        if _has_body_link(entry):
            bpath = f"{list_path}/{num}/body"
            try:
                client.get_html(bpath, check=check)
            except ApiError as e:
                log.warning("%s", e)
                failed.append(bpath)
            else:
                bodies += 1

        raw_replies = entry.get("replies")
        if raw_replies is None:
            continue
        if not isinstance(raw_replies, list):
            log.warning("term %d, interpellation %d: malformed replies %r", term, num, raw_replies)
            continue

        for rep in raw_replies:
            if not isinstance(rep, dict):
                log.warning("term %d, interpellation %d: skipping malformed reply %r", term, num, rep)
                continue
            if rep.get("prolongation") is True or rep.get("onlyAttachment") is True:
                continue
            key = rep.get("key")
            if not isinstance(key, str) or not _is_safe_key(key):
                log.warning("term %d, interpellation %d: skipping malformed reply %r", term, num, rep)
                continue

            rpath = f"{list_path}/{num}/reply/{key}/body"
            cached_file = client.raw_dir / f"{rpath}.html"
            refresh = cached_file.is_file() and _is_stale(cached_file, rep.get("lastModified"))
            try:
                client.get_html(rpath, refresh=refresh, check=check)
            except ApiError as e:
                log.warning("%s", e)
                failed.append(rpath)
                if refresh and _is_body(cached_file, num):
                    replies += 1  # the earlier copy is still there
                continue
            replies += 1

    return InterpellationsFetch(listed=len(raw_entries), bodies=bodies, replies=replies, failed=failed)


def _has_body_link(entry: dict[str, JSON]) -> bool:
    links = entry.get("links")
    if not isinstance(links, list):
        return False
    return any(isinstance(lnk, dict) and lnk.get("rel") == "body" for lnk in links)


def _is_safe_key(key: str) -> bool:
    return key not in (".", "..") and _SAFE_KEY.fullmatch(key) is not None


def _is_body(cached_file: Path, num: int) -> bool:
    try:
        parse_body(cached_file.read_text(encoding="utf-8"), num=num)
    except ValueError:
        return False
    return True


def _is_stale(cached_file: Path, last_modified: JSON) -> bool:
    if not isinstance(last_modified, str):
        return False
    try:
        dt = datetime.fromisoformat(last_modified)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_WARSAW)
    mtime = datetime.fromtimestamp(cached_file.stat().st_mtime, tz=UTC)
    return dt.astimezone(UTC) > mtime


# --- HTML parser ---


@dataclass
class _ListState:
    ordered: bool
    next_index: int


def parse_body(html: str, *, num: int) -> list[str]:
    """Extract paragraphs in document order from an interpellation or reply HTML body."""
    parser = _BodyParser()
    parser.feed(html)
    parser.close()

    if parser.h1_text is None:
        raise InterpellationParseError("no <h1> heading")
    m = _H1_NUM.search(parser.h1_text)
    if not m or int(m[1]) != num:
        raise InterpellationParseError(f"unexpected <h1>: {parser.h1_text!r} (expected nr {num})")
    return parser.paragraphs


class _BodyParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.paragraphs: list[str] = []
        self.h1_text: str | None = None

        self._ignore_depth = 0
        self._skip_tag: str | None = None
        self._skip_depth = 0
        self._in_header_p = False
        self._in_h1 = False
        self._h1_buf: list[str] = []

        self._buf: list[str] = []
        self._lists: list[_ListState] = []
        self._pending_prefix: str | None = None

        self._in_row = False
        self._in_cell = False
        self._cells: list[str] = []
        self._cell_buf: list[str] = []

        self._script: str | None = None
        self._script_buf: list[str] = []

    def close(self) -> None:
        super().close()
        self._finish_h1()
        self._finish_row()
        self._flush_paragraph()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            self._ignore_depth = 0
            return
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth += 1
            return
        if tag in _IGNORE_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return

        attr_map = dict(attrs)
        classes = set((attr_map.get("class") or "").split())

        if (tag == "h2" and "attachments" in classes) or (
            tag in ("ol", "ul") and "attachments-list" in classes
        ):
            self._flush_paragraph()
            self._pending_prefix = None
            self._skip_tag = tag
            self._skip_depth = 1
            return

        if tag in ("sup", "sub"):
            if self._script is not None:
                self._flush_script()
            self._script = tag
            self._script_buf = []
            return

        # Only the first <h1> is the heading of the page; authors use further ones in the text.
        if tag == "h1" and self.h1_text is None and not self._in_h1:
            self._flush_paragraph()
            self._in_header_p = False
            self._in_h1 = True
            self._h1_buf = []
            return

        if self._in_h1 and tag in _BLOCK_TAGS:
            self._finish_h1()

        if self._in_cell:
            if tag in ("td", "th"):
                self._finish_cell()
                self._in_cell = True
                self._cell_buf = []
            elif tag == "tr":
                self._finish_row()
                self._in_row = True
                self._cells = []
            elif tag in _CELL_BREAK_TAGS:
                self._flush_script()
                self._cell_buf.append(" ")
            return

        if tag == "table":
            self._flush_paragraph()
            self._in_header_p = False
            self._pending_prefix = None
            return
        if tag == "tr":
            self._finish_row()
            self._flush_paragraph()
            self._in_row = True
            self._cells = []
            return
        if tag in ("td", "th"):
            self._flush_paragraph()
            if not self._in_row:
                self._in_row = True
                self._cells = []
            self._in_cell = True
            self._cell_buf = []
            return

        if tag == "p":
            self._flush_paragraph()
            self._in_header_p = bool(classes & _HEADER_CLASSES)
            return

        if tag in _BLOCK_TAGS:
            self._in_header_p = False

        if tag == "br":
            if not self._in_header_p:
                self._flush_paragraph()
            return

        if tag == "ol":
            self._flush_paragraph()
            self._pending_prefix = None
            self._lists.append(_ListState(ordered=True, next_index=_parse_int(attr_map.get("start"), 1)))
            return
        if tag == "ul":
            self._flush_paragraph()
            self._pending_prefix = None
            self._lists.append(_ListState(ordered=False, next_index=1))
            return
        if tag == "li":
            self._flush_paragraph()
            if self._lists:
                top = self._lists[-1]
                if top.ordered:
                    idx = _parse_int(attr_map.get("value"), top.next_index)
                    top.next_index = idx + 1
                    self._pending_prefix = f"{idx}. "
                else:
                    self._pending_prefix = "- "
            return

        if tag in _BLOCK_TAGS:
            self._flush_paragraph()

    def handle_endtag(self, tag: str) -> None:
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skip_tag = None
            return
        if tag in _IGNORE_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return

        if tag in ("sup", "sub"):
            if self._script == tag:
                self._flush_script()
            return

        if tag == "h1" and self._in_h1:
            self._finish_h1()
            return

        if self._in_cell:
            if tag in ("td", "th"):
                self._finish_cell()
            elif tag in ("tr", "table"):
                self._finish_row()
            elif tag in _CELL_BREAK_TAGS:
                self._flush_script()
                self._cell_buf.append(" ")
            return

        if tag in ("tr", "table"):
            self._finish_row()
            self._flush_paragraph()
            return

        if tag == "p":
            if self._in_header_p:
                self._in_header_p = False
            else:
                self._flush_paragraph()
            return

        if tag == "li":
            self._flush_paragraph()
            self._pending_prefix = None
            return

        if tag in ("ol", "ul"):
            self._flush_paragraph()
            self._pending_prefix = None
            ordered = tag == "ol"
            for i in range(len(self._lists) - 1, -1, -1):
                if self._lists[i].ordered == ordered:
                    del self._lists[i:]
                    break
            return

        if tag in _BLOCK_TAGS:
            self._flush_paragraph()

    def handle_data(self, data: str) -> None:
        if self._skip_tag is not None or self._ignore_depth > 0 or self._in_header_p:
            return
        if self._in_h1:
            self._h1_buf.append(data)
            return
        if self._script is not None:
            self._script_buf.append(data)
            return
        if self._in_cell:
            self._cell_buf.append(data)
            return
        self._buf.append(data)

    def _flush_script(self) -> None:
        if self._script is None:
            return
        rendered = format_script("".join(self._script_buf), sup=self._script == "sup")
        self._script = None
        self._script_buf = []
        if not rendered:
            return
        if self._in_cell:
            self._cell_buf.append(rendered)
        elif not self._in_header_p and not self._in_h1:
            self._buf.append(rendered)

    def _finish_h1(self) -> None:
        if not self._in_h1:
            return
        self._in_h1 = False
        if self.h1_text is None:
            self.h1_text = _WS.sub(" ", "".join(self._h1_buf)).strip()
        self._h1_buf = []

    def _finish_cell(self) -> None:
        if not self._in_cell:
            return
        self._flush_script()
        self._cells.append(_WS.sub(" ", "".join(self._cell_buf)).strip())
        self._cell_buf = []
        self._in_cell = False

    def _finish_row(self) -> None:
        if self._in_cell:
            self._finish_cell()
        if not self._in_row:
            return
        if any(self._cells):
            self.paragraphs.append(_WS.sub(" ", " | ".join(self._cells)).strip())
        self._cells = []
        self._in_row = False

    def _flush_paragraph(self) -> None:
        self._flush_script()
        if not self._buf:
            return
        text = _WS.sub(" ", "".join(self._buf)).strip()
        self._buf = []
        if not text:
            return
        if self._pending_prefix is not None:
            text = self._pending_prefix + text
            self._pending_prefix = None
        self.paragraphs.append(text)


def _parse_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default
