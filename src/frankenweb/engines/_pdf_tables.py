"""Optional ruled-table pass. Only the child loads pdfplumber."""

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, closing
from io import BytesIO
from itertools import pairwise, product
from typing import Any, NamedTuple

from ..envelope.budget import MAX_BYTES

type Box = tuple[float, float, float, float]
type Table = tuple[Box, str, str]  # bounds, original characters, Markdown

# Docling normalises typographic punctuation in its text items.
_PUNCT = str.maketrans("\u2013\u2014−‘’“”", "---''\"\"")
_NUMERIC = {"min", "max", "typ", "value"}


def signature(text: str) -> Counter[str]:
    return Counter("".join(unicodedata.normalize("NFKC", text).translate(_PUNCT).split()))


def read(raw: bytes) -> dict[int, list[Table]]:
    """Leave room for the worker to return the plain text before its deadline."""
    remaining = float(os.environ.get("DOCLING_DEADLINE", "inf")) - time.monotonic() - 0.5
    if remaining <= 0:
        return {}
    try:
        data = subprocess.run(
            ["setpriv", "--pdeathsig=KILL", "--", sys.executable, "-IBm", __name__],
            input=raw,
            stdout=subprocess.PIPE,
            check=True,
            timeout=min(5, remaining),
        ).stdout
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        data = exc.stdout or b""
    # A killed child may have written only part of the last UTF-8 record.
    return dict(json.loads(line) for line in data.split(b"\n")[:-1])


def _ruled(page: Any) -> int:
    """Path segments on a page that may hold a grid, 0 for any other page."""
    import pypdfium2 as pdfium

    if page.get_rotation():
        return 0
    horizontal = set()
    vertical = set()
    segments = 0
    for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_PATH]):
        segments += pdfium.raw.FPDFPath_CountSegments(obj)
        if segments > 10_000:  # Skip dense drawings.
            return 0
        left, b, r, t = obj.get_bounds()
        if r - left >= 8 and t - b <= 4:
            horizontal.add(round(t))
        if r - left <= 4 and t - b >= 6:
            vertical.add((round(left), round(b), round(t)))
    return segments if len(vertical) >= 2 and len(horizontal) >= 3 else 0


class Glyph(NamedTuple):
    text: str
    left: float
    top: float
    right: float
    bottom: float
    font: str = ""

    def inside(self, box: Box) -> bool:
        left, t, r, b = box
        return left <= (self.left + self.right) / 2 < r and t <= (self.top + self.bottom) / 2 < b


def _reference(page: Any) -> list[Glyph]:
    import pypdfium2 as pdfium

    height = page.get_height()
    chars = []
    with closing(page.get_textpage()) as text:
        for i in range(text.count_chars()):
            char = chr(pdfium.raw.FPDFText_GetUnicode(text, i))
            if not char.isspace():
                left, b, r, t = text.get_charbox(i)
                chars.append(Glyph(char, left, height - t, r, height - b))
    return chars


def _text(chars: list[Glyph]) -> str:
    return "".join(c.text for c in chars if not c.text.isspace())


def _cell(chars: list[Glyph], reference: list[Glyph], box: Box) -> str | None:
    check = [c for c in reference if c.inside(box)]
    # PDFium marks a hyphen at a line break with STX.
    if _text(chars) != _text(check).replace("\x02", "-"):
        return None
    left, t, r, b = box
    if any(
        c.left < left - 1 or c.right > r + 1 or c.top < t - 1 or c.bottom > b + 1 for c in check
    ):
        return None
    parts = []
    previous = None
    for c in chars:
        if previous:
            # A raised digit or sign must never become part of the base number.
            if (
                c.text in "0123456789+-−\u2013"
                and previous.text.isalnum()
                and (c.bottom < previous.bottom - (previous.bottom - previous.top) * 0.2)
            ):
                return None
            if (
                c.left < previous.left - 0.5
                or c.left - previous.right > 1.8
                or c.top >= previous.bottom
            ):
                parts.append(" ")
        parts.append(c.text)
        previous = c
    value = " ".join("".join(parts).split())
    if len(value) > 300 or re.search(r"\d[.]\s+\d", value):
        return None
    return value


def _grid(table: Any, native: list[Glyph], reference: list[Glyph]) -> Table | None:
    rows = table.rows
    xs = [col.bbox[0] for col in table.columns] + [table.bbox[2]]
    ys = [row.bbox[1] for row in rows] + [table.bbox[3]]
    if not (3 <= len(rows) <= 60 and 2 <= len(xs) - 1 <= 12):
        return None
    if any(b - a < 9 for a, b in pairwise(xs)) or any(b - a > 105 for a, b in pairwise(ys)):
        return None
    # A single divided strip between full-width captions is a diagram.
    if sum(any(cell and cell[2] < xs[-1] for cell in row.cells) for row in rows) < 2:
        return None
    native = [c for c in native if c.inside(table.bbox)]
    reference = [c for c in reference if c.inside(table.bbox)]
    body = Counter(c.font for c in native if c.top >= ys[1] and c.text.isalnum())
    if not body:
        return None
    grid = [[""] * (len(xs) - 1) for _ in rows]
    covered: set[tuple[int, int]] = set()
    populated: set[int] = set()
    owner: dict[Glyph, Box] = {}
    for i, row in enumerate(rows):
        for j, box in enumerate(row.cells):
            if (i, j) in covered:
                continue
            if box is None:
                # A missing outside stroke is bounded by the header above.
                if not i or j != len(xs) - 2:
                    return None
                box = (xs[j], ys[i], xs[-1], ys[i + 1])
            _, _, right, bottom = box
            if right not in xs or bottom not in ys:
                return None
            end, down = xs.index(right), ys.index(bottom)
            headers = [v.lower() for v in grid[0][j:end]] if i else []
            # Some sheets draw the MIN/MAX divider in the header alone.
            split_x = headers == ["min", "max"]
            numeric = bool(headers) and headers[0] in _NUMERIC
            if numeric and end > j + 1 and not split_x:
                return None
            split_y = numeric and down > i + 1
            # Expand shared labels and units. For a divided numeric cell
            # read each part independently, including any empty MIN slot.
            for y, x in product(range(i, down), range(j, end)):
                if (y, x) in covered:
                    return None
                covered.add((y, x))
                row_index = y if split_y else i
                col_index = x if split_x else j
                if (y, x) != (row_index, col_index):
                    grid[y][x] = grid[row_index][col_index]
                    continue
                part = (xs[x], ys[y], xs[x + 1 if split_x else end], ys[y + 1 if split_y else down])
                chars = [c for c in native if c.inside(part)]
                # Widely separated runs in an undivided span may be distinct values.
                if end > j + 1 and not split_x:
                    gaps = [
                        b.left - a.right
                        for a, b in pairwise(c for c in chars if not c.text.isspace())
                        if abs(a.bottom - b.bottom) < 3 and b.left - a.right > 8
                    ]
                    if len(gaps) > 1 or (
                        j == 0 and end == len(xs) - 1 and any(g > 20 for g in gaps)
                    ):
                        return None
                owner.update(dict.fromkeys(chars, part))
                value = _cell(chars, reference, part)
                if value is None or (split_y and not value):
                    return None
                # A drawing can be the entire value of a seemingly empty cell.
                if not value and any(
                    part[0] < obj["x0"] < obj["x1"] < part[2]
                    and part[1] < obj["top"] < obj["bottom"] < part[3]
                    for obj in table.page.curves + table.page.images
                ):
                    return None
                # Repeating a number across rows or into a measurement
                # column would invent separate counts or readings.
                if re.match(r"[^\w]*\d", value) and (
                    (down > i + 1 and not split_y)
                    or (not split_x and _NUMERIC.intersection(headers[1:]))
                ):
                    return None
                if re.search(r"\d\s+[+±−$£€₽¥-]*\s*\d", value) and (
                    numeric or not any(c.isalpha() for c in value)
                ):
                    return None
                grid[y][x] = value
                if value and (down == i + 1 or split_y):
                    populated.add(y)
    # Each band needs text of its own. A wrapped label spanning several
    # bands cannot establish that any one of them is a real row.
    if len(populated) != len(rows):
        return None
    # A short rule over a pin name can negate it.
    for mark in table.page.lines + table.page.rects:
        if mark["height"] > 1 or mark["width"] < 3 or not ys[0] < mark["top"] < ys[-1]:
            continue
        if not any(left + 1 < mark["x0"] and mark["x1"] < r - 1 for left, r in pairwise(xs)):
            continue
        if any(abs(c.left - mark["x0"]) < 1 and abs(c.top - mark["top"]) < 2 for c in native):
            return None
    # Both readers can agree even when a divider cuts through a word.
    if any(
        not a.text.isspace()
        and not b.text.isspace()
        and abs(a.bottom - b.bottom) < 1
        and b.left > a.left
        and b.left - a.right < 0.9
        and owner[a] != owner[b]
        for a, b in pairwise(native)
    ):
        return None
    # A continuation may start with a part number and a price. Only promote
    # unmistakable labels to a header, otherwise keep every row as data.
    header_fonts = {c.font for c in native if c.top < ys[1] and c.text.isalpha()}
    if (
        not header_fonts
        or body.most_common(1)[0][0] in header_fonts
        or not any(re.search(r"[^\W\d_]{2}", v) for v in grid[0])
        or any(re.fullmatch(r"[+±$£€₽¥−-]?\d+(?:[.,]\d+)*%?", v) for v in grid[0])
    ):
        grid.insert(0, [""] * len(grid[0]))
    if any(not any(col) for col in zip(*grid, strict=True)):
        return None
    if any(not any(row[:-1]) for row in grid[1:]):
        return None
    grid.insert(1, ["---"] * len(grid[0]))
    markdown = "\n".join(
        "| " + " | ".join(v.replace("|", r"\|") for v in row) + " |" for row in grid
    )
    return table.bbox, _text(native), markdown.replace("\u2013", "-").replace("\u2014", "-")


def _visible(obj: dict[str, Any]) -> bool:
    # A white background behind text contributes no visible cell edges.
    return not (
        obj["object_type"] == "rect"
        and not obj["stroke"]
        and obj["width"] > 8
        and obj["height"] > 8
        and obj["non_stroking_color"] in (1, (1,), (1, 1, 1), (0, 0, 0, 0))
    )


def _overlap(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _outside(c: dict[str, Any], box: Box) -> bool:
    x = (c["x0"] + c["x1"]) / 2
    return not c["text"].isspace() and not box[0] <= x < box[2]


def _extract(raw: bytes) -> Iterator[tuple[int, list[Table]]]:
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(raw) as pdf, ExitStack() as stack:
        doc = None
        costs = []
        for index in range(len(pdf)):
            with closing(pdf[index]) as page:
                if cost := _ruled(page):
                    costs.append((cost, index))
        # Drawings come last, so a timeout costs them before any plain table.
        for _, index in sorted(costs):
            with closing(pdf[index]) as page:
                if doc is None:
                    import pdfplumber

                    doc = stack.enter_context(pdfplumber.open(BytesIO(raw)))
                original = doc.pages[index]
                source = original.filter(_visible)
                tables = source.find_tables()
                # Narrow repeated gutters can draw both sides of a single rule.
                if any(
                    sum(b.bbox[0] - a.bbox[0] < 7 for a, b in pairwise(t.columns)) > 2
                    for t in tables
                ):
                    # Snapping can drop an outer column. Every character of the
                    # first grid must still be inside.
                    first = tables
                    tables = [
                        t
                        for t in source.find_tables({"snap_x_tolerance": 6})
                        if not any(
                            _outside(c, t.bbox)
                            for f in first
                            if _overlap(f.bbox, t.bbox)
                            for c in source.crop(f.bbox, strict=False).chars
                        )
                    ]
                if tables:
                    reference = _reference(page)
                    native = [
                        Glyph(c["text"], c["x0"], c["top"], c["x1"], c["bottom"], c["fontname"])
                        for c in source.chars
                    ]
                    if kept := [g for t in tables if (g := _grid(t, native, reference))]:
                        yield source.page_number, kept
                original.close()


if __name__ == "__main__":
    from ..hardening import no_dumps
    from ._docling import _offline

    no_dumps()
    sys.addaudithook(_offline)
    remaining = MAX_BYTES
    for record in _extract(sys.stdin.buffer.read(MAX_BYTES + 1)):
        data = json.dumps(record, ensure_ascii=False).encode() + b"\n"
        remaining -= len(data)
        if remaining < 0:
            break
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
