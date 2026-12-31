"""Generic typed blocks from main-content HTML (plan 8.1): links, tables, images.

generic_blocks(main_html, base_url) is the one entry point. The core calls it on the
MainContent selection when it builds the Envelope; site routes (S2.2) fill
product_facts and variants, and may add their own tables, links and images.

Pure and bounded: no network, no session data, and every count and text has a cap,
so a 2 MB page gives a block list of known size. Empty blocks are left out.
"""

import json
from html.parser import HTMLParser

from . import normalise
from .page_images import IMAGES_MAX, image_source
from .types import Block, ImageItem, Images, LinkItem, Links, Table
from .urls import resolve, warn

BLOCK_BYTES_MAX = 512 * 1024
LINKS_MAX = 500
TABLES_MAX = 50
ROWS_MAX = 500  # rows per table
COLS_MAX = 50  # cells per row
TEXT_MAX = 300  # characters of a link text, an alt text or a table cell
_BREAKS = {"br", "p", "div", "li", "tr", "td", "th"}


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= TEXT_MAX else text[: TEXT_MAX - 1] + "…"


def _append(text: str, data: str) -> str:
    return text + data[: TEXT_MAX + 1 - len(text)]


class _Scan(HTMLParser):
    def __init__(self, base: str, warnings: list[str] | None) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.warnings = warnings
        self.remaining = BLOCK_BYTES_MAX
        self.links: dict[str, str] = {}  # href -> first nonempty text, in page order
        self.images: dict[str, str] = {}  # src -> alt
        self.tables: list[Table] = []
        self._a: tuple[str, str] | None = None
        self._depth = 0  # <table> nesting; only the outermost makes a block
        self._table: Table | None = None
        self._row: list[str] | None = None
        self._row_heads = True  # every cell of the current row so far is a <th>
        self._cell: str | None = None
        self._caption: str | None = None

    def _reserve(self, *values: str) -> bool:
        # Charge the JSON string bytes and a conservative allowance for
        # keys, delimiters and nested arrays before retaining each item.
        size = 64 + sum(len(json.dumps(v, ensure_ascii=False).encode()) for v in values)
        if size > self.remaining:
            warn(self.warnings, "generic blocks reached the byte limit")
            return False
        self.remaining -= size
        return True

    def _end_anchor(self) -> None:
        if self._a:
            href, text = self._a
            if href and href not in self.links and len(self.links) < LINKS_MAX:
                text = _clip(text)
                if self._reserve(href, text):
                    self.links[href] = text
            elif href and self.links.get(href) == "" and (label := _clip(text)):
                if self._reserve(label):
                    self.links[href] = label
            self._a = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "a":
            self._end_anchor()
            href = resolve(self.base, a.get("href"), self.warnings)
            if len(self.links) < LINKS_MAX or self.links.get(href) == "":
                self._a = href, ""
        elif tag == "img":
            src = image_source(self.base, a)
            if src and src not in self.images and len(self.images) < IMAGES_MAX:
                alt = _clip(a.get("alt") or "")
                if self._reserve(src, alt):
                    self.images[src] = alt
        elif tag == "table":
            self._depth += 1
            if self._depth == 1 and len(self.tables) < TABLES_MAX:
                self._table = Table()
        elif self._table is not None and self._depth == 1:
            if tag == "tr":
                self._end_row()
                self._row, self._row_heads = [], True
            elif tag in ("td", "th"):
                self._end_cell()
                if self._row is None:
                    self._row, self._row_heads = [], True
                self._cell = ""
                self._row_heads = self._row_heads and tag == "th"
            elif tag == "caption":
                self._caption = ""
        if tag in _BREAKS and self._cell is not None:
            self._cell = _append(self._cell, " ")  # words of two blocks in one cell stay apart

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._end_anchor()
        elif tag == "table" and self._depth:
            if self._depth == 1:
                self.finish()
            self._depth -= 1
        elif self._table is not None and self._depth == 1:
            if tag in ("td", "th"):
                self._end_cell()
            elif tag == "tr":
                self._end_row()
            elif tag == "caption" and self._caption is not None:
                caption = _clip(self._caption)
                if self._reserve(caption):
                    self._table.caption = caption
                self._caption = None

    def handle_data(self, data: str) -> None:
        if self._a:
            self._a = self._a[0], _append(self._a[1], data)
        if self._cell is not None:
            self._cell = _append(self._cell, data)
        if self._caption is not None:
            self._caption = _append(self._caption, data)

    def _end_cell(self) -> None:
        if self._cell is not None and self._row is not None and len(self._row) < COLS_MAX:
            cell = _clip(self._cell)
            if self._reserve(cell):
                self._row.append(cell)
        self._cell = None

    def finish(self) -> None:
        """Keep a table the page never closed."""
        if self._table is not None:
            self._end_row()
            if self._table.rows or self._table.columns:
                self.tables.append(self._table)
            self._table = None

    def _end_row(self) -> None:
        self._end_cell()
        t, row = self._table, self._row
        self._row = None
        if t is None or not row or not any(row):
            return
        if self._row_heads and not t.columns and not t.rows:
            t.columns = row
        elif len(t.rows) < ROWS_MAX:
            t.rows.append(row)


def markdown_tables(markdown: str, warnings: list[str] | None = None) -> list[Block]:
    """Tables from normalized Markdown, with the same limits as HTML tables."""
    scan = _Scan("", warnings)
    out: list[Block] = []
    for code, lines in normalise.segments(markdown.split("\n")):
        if code:
            continue
        i = 0
        while i + 1 < len(lines):
            if not (
                lines[i].startswith("| ")
                and lines[i + 1].startswith("| ")
                and normalise._is_delim(lines[i + 1])
            ):
                i += 1
                continue
            columns = [_clip(v) for v in normalise._cells(lines[i])[:COLS_MAX]]
            if len(out) >= TABLES_MAX or not scan._reserve(*columns):
                return out
            table = Table(columns=columns)
            i += 2
            while i < len(lines) and lines[i].startswith("| "):
                if len(table.rows) < ROWS_MAX:
                    row = [_clip(v) for v in normalise._cells(lines[i])[:COLS_MAX]]
                    if not scan._reserve(*row):
                        return out
                    table.rows.append(row)
                i += 1
            if table.rows:
                out.append(table)
    return out


def generic_blocks(main_html: str, base_url: str, warnings: list[str] | None = None) -> list[Block]:
    """Links, tables and images of a main-content selection, links and image
    sources resolved against base_url. javascript:, data: and empty targets are
    dropped; each link and image appears once (its first text)."""
    scan = _Scan(base_url, warnings)
    scan.feed(main_html)
    scan.close()
    scan._end_anchor()
    scan.finish()
    out: list[Block] = []
    if scan.links:
        out.append(Links([LinkItem(text, href) for href, text in scan.links.items()]))
    out.extend(scan.tables)
    if scan.images:
        out.append(Images([ImageItem(src, alt) for src, alt in scan.images.items()]))
    return out
