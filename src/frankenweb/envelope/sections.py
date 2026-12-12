"""Markdown structure for rendering: sections by heading, and page cuts.

Both know fenced code: a "# comment" inside ``` is not a heading, and a blank line
inside a code block is not a block boundary.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from io import StringIO
from itertools import islice

from .tokens import ATX, FENCE, LINK, code_spans, heading_text

OUTLINE_MAX = 30  # headings named in a "no section matches" warning


@dataclass(frozen=True)
class Heading:
    level: int
    text: str  # plain text: links, emphasis and code marks removed
    start: int  # character offset of the heading line


def _lines(text: str) -> Iterator[tuple[int, str, bool]]:
    """(offset, line, in_code) for every line, the line break included in line."""
    pos = 0
    fence: re.Pattern[str] | None = None
    for match in re.finditer(r"[^\r\n]*+(?:\r\n?|\n|$)", text):
        line = match.group()
        if not line:
            break
        bare = line.rstrip("\r\n")
        if fence is not None:
            yield pos, line, True
            if fence.match(bare):
                fence = None
        elif m := FENCE.match(bare):
            yield pos, line, True
            mark = m.group(1)
            fence = re.compile(rf"^ {{0,3}}{re.escape(mark[0])}{{{len(mark)},}}[ \t]*$")
        else:
            yield pos, line, False
        pos += len(line)


def plain(text: str) -> str:
    text = LINK.sub(r"\1", text)
    text = re.sub(r"[*_`]+", "", text)
    return " ".join(text.split())


def headings(markdown: str) -> Iterator[Heading]:
    for pos, line, code in _lines(markdown):
        if code:
            continue
        m = ATX.match(line.rstrip("\r\n"))
        if m:
            yield Heading(len(m.group(1)), plain(heading_text(m)), pos)


def select(markdown: str, wanted: tuple[str, ...]) -> tuple[str, list[str]]:
    """(the sections whose heading matches, the names nothing matched).

    A name matches a heading that contains it, case and spacing ignored. A section
    runs from its heading to the next heading of the same or a higher level, so it
    keeps its subsections. Matched sections come back in page order, each once,
    joined by a blank line.
    """
    heads = headings(markdown)
    keys = [" ".join(w.split()).casefold() for w in wanted]
    body = StringIO()

    def append(start: int, end: int) -> None:
        if body.tell():
            body.write("\n")
        body.write(markdown[start:end].strip("\n"))
        body.write("\n")

    hit = [False] * len(keys)
    # A selected parent already covers matching descendants. End it only
    # on a sibling or ancestor, but still record hits inside the selection.
    active: Heading | None = None
    for h in heads:
        if active and h.level <= active.level:
            append(active.start, h.start)
            active = None
        folded = h.text.casefold()
        matched = [k for k, key in enumerate(keys) if key in folded]
        if not matched:
            continue
        for k in matched:
            hit[k] = True
        if active is None:
            active = h
    if active:
        append(active.start, len(markdown))
    missing = [w for w, ok in zip(wanted, hit, strict=True) if not ok]
    return body.getvalue(), missing


def outline(markdown: str) -> list[str]:
    return [h.text[:200] for h in islice(headings(markdown), OUTLINE_MAX)]


def cut(text: str, start: int, max_chars: int | None) -> int:
    """Where the page that starts at start ends: an offset into text.

    The page is text[start:end], so the pages joined give text back exactly, and
    every page has at least one character. Preferred cut, in order: after a blank
    line outside code, after a line break outside code, in the second half of the
    page; then the same anywhere in the page; then after any line break (inside a
    code block longer than the page); then before an inline link or code span,
    then a grapheme boundary. An oversized fence continues on the next page
    without synthetic delimiters. An oversized token splits at a grapheme,
    an oversized grapheme at the hard code point limit.
    """
    if max_chars is None or start + max_chars >= len(text):
        return len(text)
    limit = start + max_chars
    block = outside = inside = start
    for pos, line, code in _lines(text):
        end = pos + len(line)
        if end > limit:
            break
        if end <= start:
            continue
        if code:
            inside = end
        elif not line.strip():
            block = end
        else:
            outside = end
    half = start + max_chars // 2
    for candidate in (block, outside):
        if candidate > start and candidate >= half:
            return candidate
    for candidate in (block, outside, inside):
        if candidate > start:
            return candidate
    # Only this line can straddle the limit. When a token starts later
    # than the page start, leave it for the next page.
    if not code:
        for a, b in code_spans(line):
            if start < pos + a < limit < pos + b:
                limit = pos + a
                break
        for match in LINK.finditer(line):
            if start < pos + match.start() < limit < pos + match.end():
                limit = pos + match.start()
                break

    import regex  # Unicode extended grapheme clusters, including CRLF and ZWJ

    last = start
    for cluster in regex.finditer(r"\X", text, pos=start):
        if cluster.end() > limit:
            break
        last = cluster.end()
        if last == limit:
            break
    return last if last > start else limit
