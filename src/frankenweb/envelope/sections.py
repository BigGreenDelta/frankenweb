"""Markdown structure for rendering: sections by heading, and page cuts.

Both know fenced code: a "# comment" inside ``` is not a heading, and a blank line
inside a code block is not a block boundary.
"""

import re
from dataclasses import dataclass

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
OUTLINE_MAX = 30  # headings named in a "no section matches" warning


@dataclass(frozen=True)
class Heading:
    level: int
    text: str  # plain text: links, emphasis and code marks removed
    start: int  # character offset of the heading line


def _lines(text: str) -> list[tuple[int, str, bool]]:
    """(offset, line, in_code) for every line, the line break included in line."""
    out: list[tuple[int, str, bool]] = []
    pos = 0
    fence: re.Pattern[str] | None = None
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if fence is not None:
            out.append((pos, line, True))
            if fence.match(bare):
                fence = None
        elif m := _FENCE.match(bare):
            out.append((pos, line, True))
            mark = m.group(1)
            fence = re.compile(rf"^ {{0,3}}{re.escape(mark[0])}{{{len(mark)},}}[ \t]*$")
        else:
            out.append((pos, line, False))
        pos += len(line)
    return out


def plain(text: str) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_`]+", "", text)
    return " ".join(text.split())


def headings(markdown: str) -> list[Heading]:
    found = []
    for pos, line, code in _lines(markdown):
        if code:
            continue
        m = _ATX.match(line.rstrip("\r\n"))
        if m:
            found.append(Heading(len(m.group(1)), plain(m.group(2) or ""), pos))
    return found


def select(markdown: str, wanted: tuple[str, ...]) -> tuple[str, list[str]]:
    """(the sections whose heading matches, the names nothing matched).

    A name matches a heading that contains it, case and spacing ignored. A section
    runs from its heading to the next heading of the same or a higher level, so it
    keeps its subsections. Matched sections come back in page order, each once,
    joined by a blank line.
    """
    heads = headings(markdown)
    keys = [" ".join(w.split()).casefold() for w in wanted]
    spans: list[tuple[int, int]] = []
    hit = [False] * len(keys)
    for i, h in enumerate(heads):
        matched = [k for k, key in enumerate(keys) if key in h.text.casefold()]
        if not matched:
            continue
        for k in matched:
            hit[k] = True
        end = next((n.start for n in heads[i + 1 :] if n.level <= h.level), len(markdown))
        if spans and h.start < spans[-1][1]:
            continue  # inside a section already taken
        spans.append((h.start, end))
    body = "\n\n".join(markdown[a:b].strip("\n") for a, b in spans)
    missing = [w for w, ok in zip(wanted, hit, strict=True) if not ok]
    return (body + "\n" if body else ""), missing


def outline(markdown: str) -> list[str]:
    return [h.text for h in headings(markdown)[:OUTLINE_MAX]]


def cut(text: str, start: int, max_chars: int | None) -> int:
    """Where the page that starts at start ends: an offset into text.

    The page is text[start:end], so the pages joined give text back exactly, and
    every page has at least one character. Preferred cut, in order: after a blank
    line outside code, after a line break outside code, in the second half of the
    page; then the same anywhere in the page; then after any line break (inside a
    code block longer than the page); then max_chars characters flat.
    """
    if max_chars is None or start + max_chars >= len(text):
        return len(text)
    limit = start + max_chars
    blocks: list[int] = []
    lines: list[int] = []
    in_code: list[int] = []
    for pos, line, code in _lines(text):
        end = pos + len(line)
        if end > limit:
            break
        if end <= start:
            continue
        if code:
            in_code.append(end)
        elif not line.strip():
            blocks.append(end)
        else:
            lines.append(end)
    half = start + max_chars // 2
    for candidates in (
        [b for b in blocks if b >= half],
        [ln for ln in lines if ln >= half],
        blocks,
        lines,
        in_code,
    ):
        if candidates:
            return candidates[-1]
    return limit
