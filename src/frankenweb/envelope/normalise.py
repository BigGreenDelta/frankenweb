"""Markdown from engines that give only Markdown (plan 8.1): Firecrawl, document
parsers. One pass makes it read like the converter's own output:

- headings: setext headings become ATX, closing #s go, and no heading is more than
  one level deeper than the heading it sits under (# then ### becomes # then ##);
- links: relative links and bare #fragments resolve against the page URL (B2);
- tables: one style, GFM pipe tables with outer pipes and plain delimiter cells;
  HTML <table> blocks go through the converter when one is given;
- images: inline data: images give way to their alt text;
- duplicate blocks: a paragraph of DUP_MIN_CHARS or more that repeats an earlier
  one word for word is dropped (page headers and footers of a PDF, a nav menu a
  crawler kept twice). Headings and code are never dropped.

Fenced code is never touched. normalise is idempotent: normalise(normalise(x)) is
normalise(x).
"""

import re
from collections.abc import Callable, Iterator
from urllib.parse import urljoin

# A Markdown link or image target, allowing one level of parentheses (Wikipedia).
_LINK = re.compile(r"(\]\()((?:[^()\s]|\([^()\s]*\))+)((?:\s+\"[^\"]*\")?\))")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_DATA_IMG = re.compile(r"!\[([^\]]*)\]\(\s*<?data:[^)]*\)")
_DATA_IMG_TAG = re.compile(r"<img\b[^>]*\bsrc\s*=\s*[\"']?data:[^>]*>", re.I)
_DELIM_CELL = re.compile(r"^\s*(:?)-+(:?)\s*$")
_LIST_OR_QUOTE = re.compile(r"^ {0,3}([-*+>]|\d+[.)])(\s|$)")
DUP_MIN_CHARS = 40

type HtmlToMarkdown = Callable[[str, str], str]  # (html, base_url) -> Markdown


def absolute_links(markdown: str, base: str) -> str:
    """B2: resolve every relative link and #fragment against base (the page URL, or
    its <base href>). A bare "#part" becomes "<page path>#part"; "../x.html" is
    resolved from the page path, not from the host root."""

    def fix(m: re.Match[str]) -> str:
        href = m.group(2)
        if _SCHEME.match(href) or href.startswith("//"):
            return m.group(0)
        return f"{m.group(1)}{urljoin(base, href)}{m.group(3)}"

    return _LINK.sub(fix, markdown)


def link_targets(markdown: str) -> list[str]:
    """Every link and image target in a Markdown text, in order."""
    return [m.group(2) for m in _LINK.finditer(markdown)]


# ---------------------------------------------------------------- fences


def segments(lines: list[str]) -> Iterator[tuple[bool, list[str]]]:
    """(is_code, lines) runs: fenced code blocks (fences included) and the text
    between them. An unclosed fence runs to the end, as CommonMark has it."""
    text: list[str] = []
    i = 0
    while i < len(lines):
        m = _FENCE.match(lines[i])
        if not m:
            text.append(lines[i])
            i += 1
            continue
        if text:
            yield False, text
            text = []
        fence = m.group(1)
        close = re.compile(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
        j = i + 1
        while j < len(lines) and not close.match(lines[j]):
            j += 1
        yield True, lines[i : j + 1]
        i = j + 1
    if text:
        yield False, text


# ---------------------------------------------------------------- headings


def _setext_to_atx(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        m = _SETEXT.match(line)
        prev = out[-1] if out else ""
        if (
            m
            and prev.strip()
            and not _ATX.match(prev)
            and "|" not in prev
            and not _LIST_OR_QUOTE.match(prev)
            and (len(out) < 2 or not out[-2].strip())  # a one-line paragraph only
        ):
            level = 1 if m.group(1)[0] == "=" else 2
            out[-1] = f"{'#' * level} {prev.strip()}"
            continue
        out.append(line)
    return out


class _Outline:
    """Heading levels with no gaps: each heading at most one level below its parent.
    A heading with no shallower heading before it keeps its own level."""

    def __init__(self) -> None:
        self.stack: list[tuple[int, int]] = []  # (level as written, level given)

    def level(self, written: int) -> int:
        while self.stack and self.stack[-1][0] >= written:
            self.stack.pop()
        given = min(self.stack[-1][1] + 1, written) if self.stack else written
        self.stack.append((written, given))
        return given


def _headings(lines: list[str], outline: _Outline) -> list[str]:
    out = []
    for line in lines:
        m = _ATX.match(line)
        if m:
            text = (m.group(2) or "").strip()
            hashes = "#" * outline.level(len(m.group(1)))
            line = f"{hashes} {text}" if text else hashes
        out.append(line)
    return out


# ---------------------------------------------------------------- tables


def _cells(row: str) -> list[str]:
    body = row.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", body)]


def _is_delim(row: str) -> bool:
    cells = _cells(row)
    return "-" in row and all(_DELIM_CELL.match(c) for c in cells)


def _delim(cell: str) -> str:
    m = _DELIM_CELL.match(cell)
    left, right = (m.group(1), m.group(2)) if m else ("", "")
    return f"{left}---{right}"


def _tables(lines: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(lines):
        head = lines[i]
        if "|" in head and i + 1 < len(lines) and _is_delim(lines[i + 1]):
            width = len(_cells(head))
            if len(_cells(lines[i + 1])) == width:
                out.append("| " + " | ".join(_cells(head)) + " |")
                out.append("| " + " | ".join(_delim(c) for c in _cells(lines[i + 1])) + " |")
                i += 2
                while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                    out.append("| " + " | ".join(_cells(lines[i])) + " |")
                    i += 1
                continue
        out.append(head)
        i += 1
    return out


def _html_tables(text: str, base: str, convert: HtmlToMarkdown | None) -> str:
    if convert is None:
        return text

    def one(m: re.Match[str]) -> str:
        md = convert(m.group(0), base).strip()
        return f"\n\n{md}\n\n" if md else m.group(0)

    return re.sub(r"<table\b.*?</table\s*>", one, text, flags=re.I | re.S)


# ---------------------------------------------------------------- duplicates


def _blocks(lines: list[str]) -> list[list[str]]:
    blocks: list[list[str]] = [[]]
    for line in lines:
        if line.strip():
            blocks[-1].append(line)
        elif blocks[-1]:
            blocks.append([])
    return [b for b in blocks if b]


def _dedupe(parts: list[tuple[bool, list[str]]]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for is_code, lines in parts:
        chunks = [lines] if is_code else _blocks(lines)
        for chunk in chunks:
            key = " ".join(" ".join(chunk).split())
            droppable = not is_code and len(key) >= DUP_MIN_CHARS and not _ATX.match(chunk[0])
            if droppable and key in seen:
                continue
            if droppable:
                seen.add(key)
            if out:
                out.append("")
            out.extend(chunk)
    return out


# ---------------------------------------------------------------- the pass


def normalise(markdown: str, url: str, convert: HtmlToMarkdown | None = None) -> str:
    """Normalise Markdown that an engine gave instead of HTML. url: the page URL,
    for links. convert: the core's converter, for HTML tables left in the text."""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    outline = _Outline()
    parts: list[tuple[bool, list[str]]] = []
    for is_code, chunk in segments(lines):
        if is_code:
            parts.append((True, chunk))
            continue
        text = "\n".join(chunk)
        text = _html_tables(text, url, convert)
        text = _DATA_IMG_TAG.sub("", _DATA_IMG.sub(r"\1", text))
        text = absolute_links(text, url)
        body = _tables(_headings(_setext_to_atx(text.split("\n")), outline))
        parts.append((False, body))
    out = "\n".join(_dedupe(parts)).strip()
    return out + "\n" if out else ""
