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

from .tokens import ATX, FENCE, code_spans, heading_text
from .urls import resolve

# A Markdown link or image target, allowing one level of parentheses (Wikipedia).
_LINK = re.compile(
    r"\]\(\s*+(?P<target><[^<>\n]*>|(?:[^()<>\s]++|\([^()\s]*\))++)"
    r"""(?P<title>\s+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?\s*\)"""
)
_DATA_DEF = re.compile(
    r"^ {0,3}\[([^\[\]\n]{1,999})\]:[ \t]*(?:\n[ \t]*)?<?data:[^\n]*$", re.I | re.M
)
_REF_IMAGE = re.compile(r"!\[([^\[\]\n]*)\](?!\()(?:\[([^\[\]\n]{0,999})\])?")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_DATA_IMG = re.compile(r"!\[([^\[\]]*)\]\(\s*<?data:[^)]*\)", re.I)
_DATA_IMG_TAG = re.compile(r"<img\b[^<>]*\bsrc\s*=\s*[\"']?data:[^<>]*>", re.I)
_DELIM_CELL = re.compile(r"^\s*(:?)-+(:?)\s*$")
_LIST_OR_QUOTE = re.compile(r"^ {0,3}([-*+>]|\d+[.)])(\s|$)")
DUP_MIN_CHARS = 40

type HtmlToMarkdown = Callable[[str, str], str]  # (html, base_url) -> Markdown


def _prose(text: str, transform: Callable[[str], str]) -> str:
    if "`" not in text:
        return transform(text)
    out = []
    start = 0
    for a, b in code_spans(text):
        out.extend((transform(text[start:a]), text[a:b]))
        start = b
    out.append(transform(text[start:]))
    return "".join(out)


def _links(text: str, base: str, warnings: list[str] | None) -> str:
    def fix(m: re.Match[str]) -> str:
        target = m["target"]
        href = target.removeprefix("<").removesuffix(">")
        url = resolve(base, href, warnings)
        if href.startswith("//") and url:
            return m.group()
        if target.startswith("<") and any(c in url for c in " ()"):
            url = f"<{url}>"
        return f"]({url}{m['title'] or ''})"

    return _LINK.sub(fix, text)


def absolute_links(markdown: str, base: str, warnings: list[str] | None = None) -> str:
    """Resolve links and fragments in prose, leaving literal examples intact."""
    return "\n".join(
        text if code else _prose(text, lambda part: _links(part, base, warnings))
        for code, chunk in segments(markdown.split("\n"))
        for text in ["\n".join(chunk)]
    )


def link_targets(markdown: str) -> list[str]:
    """Every link and image target in a Markdown text, in order."""
    return [m["target"].removeprefix("<").removesuffix(">") for m in _LINK.finditer(markdown)]


def _label(text: str) -> str:
    return " ".join(text.split()).casefold()


def _without_data_definitions(
    chunks: list[tuple[bool, list[str]]],
) -> set[str]:
    """Collect definitions before resolving images, including forward references
    across code blocks. Only remove definitions from prose.
    """
    labels: set[str] = set()

    def collect(match: re.Match[str]) -> str:
        labels.add(_label(match[1]))
        return ""

    for i, (code, lines) in enumerate(chunks):
        if not code:
            text = _prose("\n".join(lines), lambda part: _DATA_DEF.sub(collect, part))
            chunks[i] = False, text.split("\n")
    return labels


# ---------------------------------------------------------------- fences


def segments(lines: list[str]) -> Iterator[tuple[bool, list[str]]]:
    """(is_code, lines) runs: fenced code blocks (fences included) and the text
    between them. An unclosed fence runs to the end, as CommonMark has it."""
    text: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].startswith(("    ", "\t")) and (not text or not text[-1].strip()):
            if text:
                yield False, text
                text = []
            j = i + 1
            while j < len(lines) and (lines[j].startswith(("    ", "\t")) or not lines[j].strip()):
                j += 1
            while j > i + 1 and not lines[j - 1].strip():
                j -= 1
            yield True, lines[i:j]
            i = j
            continue
        m = FENCE.match(lines[i])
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
            and not ATX.match(prev)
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
        m = ATX.match(line)
        if m:
            text = heading_text(m)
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

    out = []
    last = depth = start = 0
    for tag in re.finditer(r"<(/?)table\b[^<>]*>", text, re.I):
        if not tag.group(1):
            if not depth:
                start = tag.start()
            depth += 1
        elif depth:
            depth -= 1
            if not depth:
                table = text[start : tag.end()]
                md = convert(table, base).strip()
                out.extend([text[last:start], f"\n\n{md}\n\n" if md else table])
                last = tag.end()
    out.append(text[last:])
    return "".join(out)


# ---------------------------------------------------------------- duplicates


def _blocks(lines: list[str]) -> list[list[str]]:
    blocks: list[list[str]] = [[]]
    for line in lines:
        if line.strip():
            blocks[-1].append(line)
        elif blocks[-1]:
            blocks.append([])
    return [b for b in blocks if b]


def _join_blocks(parts: list[tuple[bool, list[str]]], dedup: bool) -> tuple[list[str], bool]:
    removed = False
    seen: set[str] = set()
    out: list[str] = []
    for is_code, lines in parts:
        chunks = [lines] if is_code else _blocks(lines)
        for chunk in chunks:
            key = " ".join(" ".join(chunk).split()) if dedup and not is_code else ""
            droppable = len(key) >= DUP_MIN_CHARS and not ATX.match(chunk[0])
            if droppable and key in seen:
                removed = True
                continue
            if droppable:
                seen.add(key)
            if out:
                out.append("")
            out.extend(chunk)
    return out, removed


def deduplicate(markdown: str) -> str:
    """Apply the paragraph rule alone after cache lookup, including converted HTML."""
    parts = list(segments(markdown.split("\n")))
    lines, removed = _join_blocks(parts, True)
    if not removed:
        return markdown
    return "\n".join(lines) + ("\n" if markdown.endswith("\n") else "")


# ---------------------------------------------------------------- the pass


def normalise(
    markdown: str,
    url: str,
    convert: HtmlToMarkdown | None = None,
    warnings: list[str] | None = None,
    *,
    dedup: bool = True,
) -> str:
    """Normalise Markdown that an engine gave instead of HTML. url: the page URL,
    for links. convert: the core's converter, for HTML tables left in the text."""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    outline = _Outline()
    parts: list[tuple[bool, list[str]]] = []
    chunks = list(segments(lines))
    data_labels = _without_data_definitions(chunks) if "data:" in markdown.lower() else set()

    def image(m: re.Match[str]) -> str:
        return m[1] if _label(m[2] or m[1]) in data_labels else m[0]

    for is_code, chunk in chunks:
        if is_code:
            parts.append((True, chunk))
            continue

        def process(text: str) -> str:
            text = _html_tables(text, url, convert)
            text = _DATA_IMG_TAG.sub("", _DATA_IMG.sub(r"\1", text))
            if data_labels:
                text = _REF_IMAGE.sub(image, text)
            return _links(text, url, warnings)

        text = _prose("\n".join(chunk), process)
        body = _tables(_headings(_setext_to_atx(text.split("\n")), outline))
        parts.append((False, body))
    normalized, _ = _join_blocks(parts, dedup)
    out = "\n".join(normalized).strip("\n")
    return out + "\n" if out else ""
