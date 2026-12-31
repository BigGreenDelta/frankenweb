"""Layout hints for the native PDF reader. Only exact matches can add markup."""

import re
from collections import Counter
from collections.abc import Iterator

from ..envelope.budget import MAX_BYTES


def inspect(raw: bytes, count: int) -> dict[int, str]:
    """The inspector numbers pages from zero, Docling from one."""
    try:
        from pdf_inspector import extract_pages_markdown_bytes

        pages = extract_pages_markdown_bytes(raw).pages
        if len(pages) != count or any(p.page != i for i, p in enumerate(pages)):
            return {}
        if sum(len(p.markdown) for p in pages) > MAX_BYTES:
            return {}
        return {p.page + 1: p.markdown for p in pages if p.markdown and not p.needs_ocr}
    except Exception:
        return {}


def _rows(block: str) -> list[str]:
    """Flatten each row in reading order, including the header.

    Keep the spaces between cells. Ignoring spaces would let a split decimal
    or two joined prices through. Only the inspector's simple pipe format is
    eligible, with one column count throughout and no escaped pipes.
    """
    lines = block.splitlines()
    if len(lines) < 3 or not re.fullmatch(r"\|(?:---\|){2,}", lines[1]) or "\\" in block:
        return []
    width = lines[1].count("|")
    rows = []
    for line in [lines[0], *lines[2:]]:
        if not line.startswith("|") or not line.endswith("|") or line.count("|") != width:
            return []
        cells = [cell for cell in line.split("|") if cell]
        if not cells or (not rows and len(cells) < 2):
            return []
        rows.append(" ".join(cells))
    return rows


def matches(lines: list[str], markdown: str) -> Iterator[tuple[int, int, str]]:
    """Yield (start line, line count, Markdown) for unique, complete spans."""
    counts = Counter(lines)
    positions = {line: i for i, line in enumerate(lines) if counts[line] == 1}
    for level, title in re.findall(r"^(#{1,6}) (.+)$", markdown, re.M):
        if title in positions:
            yield positions[title], 1, f"{level} {title}"

    # A table must match contiguous native lines, with every row starting
    # on a line boundary. In particular, trailing exponents outside a cell
    # cannot compensate for a mismatch within it.
    text = " ".join(lines)
    offsets = {}
    offset = 0
    for i, line in enumerate(lines):
        offsets[offset] = i
        offset += len(line) + 1
    offsets[offset] = len(lines)
    for block in markdown.split("\n\n"):
        block = block.strip()
        if not block.startswith("|") or not (rows := _rows(block)):
            continue
        table = " ".join(rows)
        start = text.find(table)
        if start not in offsets or text.find(table, start + 1) != -1:
            continue
        end = start
        for row in rows:
            end += len(row) + 1
            if end not in offsets:
                break
        else:
            yield offsets[start], offsets[end] - offsets[start], block
