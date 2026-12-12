"""Generic typed blocks from main-content HTML (plan 8.1): links, tables, images.

generic_blocks(main_html, base_url) is the one entry point. The core calls it on the
MainContent selection when it builds the Envelope; site routes (S2.2) fill
product_facts and variants, and may add their own tables, links and images.

Pure and bounded: no network, no session data, and every count and text has a cap,
so a 2 MB page gives a block list of known size. Empty blocks are left out.
"""

from html.parser import HTMLParser
from urllib.parse import urljoin

from .types import Block, ImageItem, Images, LinkItem, Links, Table

LINKS_MAX = 500
IMAGES_MAX = 200
TABLES_MAX = 50
ROWS_MAX = 500  # rows per table
COLS_MAX = 50  # cells per row
TEXT_MAX = 300  # characters of a link text, an alt text or a table cell
_SKIP_SCHEMES = ("javascript:", "data:", "vbscript:")
_BREAKS = {"br", "p", "div", "li", "tr", "td", "th"}


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= TEXT_MAX else text[: TEXT_MAX - 1] + "…"


class _Scan(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.links: dict[str, str] = {}  # href -> first text, in page order
        self.images: dict[str, str] = {}  # src -> alt
        self.tables: list[Table] = []
        self._a: list[list[str]] = []  # open <a>: [href, text]
        self._depth = 0  # <table> nesting; only the outermost makes a block
        self._table: Table | None = None
        self._row: list[str] | None = None
        self._row_heads = True  # every cell of the current row so far is a <th>
        self._cell: list[str] | None = None
        self._caption: list[str] | None = None

    def _url(self, raw: str | None) -> str:
        raw = (raw or "").strip()
        if not raw or raw.lower().startswith(_SKIP_SCHEMES):
            return ""
        try:
            return urljoin(self.base, raw)
        except ValueError:
            return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "a":
            self._a.append([self._url(a.get("href")), ""])
        elif tag == "img":
            src = self._url(a.get("src"))
            if src and src not in self.images and len(self.images) < IMAGES_MAX:
                self.images[src] = _clip(a.get("alt") or "")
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
                self._cell = []
                self._row_heads = self._row_heads and tag == "th"
            elif tag == "caption":
                self._caption = []
        if tag in _BREAKS and self._cell is not None:
            self._cell.append(" ")  # words of two blocks in one cell stay apart

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._a:
            href, text = self._a.pop()
            if href and href not in self.links and len(self.links) < LINKS_MAX:
                self.links[href] = _clip(text)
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
                self._table.caption = _clip("".join(self._caption))
                self._caption = None

    def handle_data(self, data: str) -> None:
        for open_a in self._a:
            open_a[1] += data
        if self._cell is not None:
            self._cell.append(data)
        if self._caption is not None:
            self._caption.append(data)

    def _end_cell(self) -> None:
        if self._cell is not None and self._row is not None and len(self._row) < COLS_MAX:
            self._row.append(_clip("".join(self._cell)))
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


def generic_blocks(main_html: str, base_url: str) -> list[Block]:
    """Links, tables and images of a main-content selection, links and image
    sources resolved against base_url. javascript:, data: and empty targets are
    dropped; each link and image appears once (its first text)."""
    scan = _Scan(base_url)
    scan.feed(main_html)
    scan.close()
    scan.finish()
    out: list[Block] = []
    if scan.links:
        out.append(Links([LinkItem(text, href) for href, text in scan.links.items()]))
    out.extend(scan.tables)
    if scan.images:
        out.append(Images([ImageItem(src, alt) for src, alt in scan.images.items()]))
    return out
