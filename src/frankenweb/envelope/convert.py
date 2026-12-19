"""HTML to Markdown for every engine (plan 8.1): main content, then one converter.

    page HTML -> MainContent.select -> flatten nested <pre> -> Converter.convert

around which the core adds what the converter bake-off (bench/convert/RESULTS.md)
found it needs:

- Title: the page's <title>. The Markdown format carries it in the front matter
  (plan 8.3), so a page whose only heading is its <title> still names itself.
- Nested <pre>: some main-content HTML nests <pre><pre>, and any converter then
  fences the code twice. Inner <pre> tags are dropped first.
- Listing pages: on a page like a news front page, main-content selection keeps
  the text of the items but drops their links. When many links lost that way
  (links_lost), the whole page goes through the converter's own boilerplate
  removal instead (Converter.convert_page), which keeps them.
- Product grids: restore omitted cards from Magento's storefront markup.
- Links: resolved against the page URL, or its <base href> when it sets one (B2).
"""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

from lxml import etree
from lxml.html import fromstring

from ..engines.base import Converter, MainContent
from . import budget
from .blocks import LINKS_MAX, generic_blocks
from .normalise import absolute_links, link_targets
from .types import Block
from .urls import resolve

_PRE_TAG = re.compile(r"<(/?)pre\b[^<>]*>", re.I)
ANCHORS_MAX = 5000
TITLE_MAX = 1024

# Link-loss fallback (see links_lost). Measured on the corpus (PR notes): the
# listing page loses 84 of the 84 links whose text it kept; the worst article loses
# 43 of 267 (16 %), the worst short page 7 of 11.
LOST_MIN = 20  # at least this many links lost ...
LOST_SHARE = 0.5  # ... and at least this share of the links whose text was kept
ANCHOR_MIN_CHARS = 12  # shorter anchor texts ("next", "1", "reply") prove nothing


@dataclass(frozen=True)
class Converted:
    title: str
    markdown: str
    whole_page: bool = False  # the link-loss fallback made this Markdown
    # Generic typed blocks (blocks.generic_blocks) of the HTML the Markdown came from:
    # the selection, or the whole page when the fallback ran.
    blocks: tuple[Block, ...] = ()
    warnings: tuple[str, ...] = ()


class _Page(HTMLParser):
    """Visit real tags once. At most one title and one anchor are open."""

    def __init__(self, html: str, url: str) -> None:
        super().__init__()
        self.warnings: list[str] = []
        self.base = url
        self._based = False
        self.title = ""
        self._title: str | None = None
        self.anchors: list[tuple[str, str]] = []
        self._anchor: tuple[str, str] | None = None
        self._html = html
        self._line = 1
        self._offset = 0
        self._edits: list[tuple[int, int, str]] = []
        self.feed(html)
        self.close()
        self._end_anchor()

    def _replace_tag(self, tag: str) -> None:
        # Even the selector can discard the entire article on a malformed base.
        # Use parser positions so comments and script literals stay intact.
        line, col = self.getpos()
        while self._line < line:
            self._offset = self._html.index("\n", self._offset) + 1
            self._line += 1
        start = self._offset + col
        self._edits.append((start, start + len(self.get_starttag_text() or ""), tag))

    def cleaned(self) -> str:
        if not self._edits:
            return self._html
        out = []
        last = 0
        for start, end, replacement in self._edits:
            out.extend([self._html[last:start], replacement])
            last = end
        out.append(self._html[last:])
        return "".join(out)

    def _end_anchor(self) -> None:
        if self._anchor:
            self.anchors.append(self._anchor)
            self._anchor = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title" and not self.title and self._title is None:
            self._title = ""
        elif tag == "base" and not self._based and "href" in dict(attrs):
            self._based = True
            base = resolve(self.base, dict(attrs)["href"], self.warnings)
            if base and urlsplit(base).scheme in ("http", "https"):
                self.base = base
            else:
                self._replace_tag("")
        elif tag == "a":
            self._end_anchor()
            if len(self.anchors) < ANCHORS_MAX:
                href = dict(attrs).get("href") or ""
                if href and not resolve(self.base, href, self.warnings):
                    self._replace_tag("<a>")
                    href = ""
                self._anchor = href, ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._end_anchor()
        elif tag == "title" and self._title is not None:
            self.title = " ".join(self._title.split())
            self._title = None

    def handle_data(self, data: str) -> None:
        if self._title is not None:
            self._title += data[: TITLE_MAX - len(self._title)]
        if self._anchor:
            href, text = self._anchor
            self._anchor = href, text + data[: TITLE_MAX - len(text)]


def page_title(html: str) -> str:
    return _Page(html, "").title


def base_url(html: str, page_url: str) -> str:
    return _Page(html, page_url).base


def flatten_pre(html: str) -> str:
    """Drop every <pre> inside another <pre>, with its matching </pre>.

    A literal "<pre>" in code text is escaped (&lt;pre&gt;), so only tags match.
    """
    out: list[str] = []
    depth = 0
    last = 0
    for m in _PRE_TAG.finditer(html):
        closing = m.group(1) == "/"
        keep = depth <= 1 if closing else depth == 0
        out.append(html[last : m.start()])
        if keep:
            out.append(m.group(0))
        depth = max(depth - 1, 0) if closing else depth + 1
        last = m.end()
    out.append(html[last:])
    return "".join(out)


def anchors(html: str) -> list[tuple[str, str]]:
    return _Page(html, "").anchors


def _flat(markdown: str) -> str:
    """Markdown text with link targets cut out, whitespace collapsed."""
    return " ".join(re.sub(r"\]\([^()]*\)", "]", markdown).split())


def links_lost(html: str, markdown: str, base: str) -> tuple[int, int]:
    """(lost, kept_text): of the page's links whose anchor text made it into the
    Markdown, how many lost their target on the way.

    Only links with a real target and an anchor text of ANCHOR_MIN_CHARS or more
    count. A link whose text is gone was dropped as boilerplate, which is fine;
    one whose text stayed but whose target did not is a lost link.
    """
    return _loss(anchors(html), markdown, base)


def _loss(items: list[tuple[str, str]], markdown: str, base: str) -> tuple[int, int]:
    targets = set(link_targets(markdown))
    flat = _flat(markdown)
    lost = kept = 0
    for href, raw_text in items:
        text = " ".join(raw_text.split())
        if len(text) < ANCHOR_MIN_CHARS or not href or href.startswith(("#", "javascript:")):
            continue
        target = resolve(base, href)
        if target and text in flat:
            kept += 1
            if target not in targets:
                lost += 1
    return lost, kept


def lost_too_many(lost: int, kept: int) -> bool:
    return lost >= LOST_MIN and lost >= LOST_SHARE * kept


def _product_cards(html: str, markdown: str, base: str) -> str:
    """Recover linked products that the main-content selection left out."""
    if "product-items" not in html or "product-item-link" not in html:
        return ""
    try:
        root = fromstring(html)
    except etree.ParserError, ValueError:
        return ""
    seen = set(link_targets(markdown))
    listing = etree.Element("ul")
    for grid in root.find_class("product-items"):
        # Magento wraps recommendation rails in a block.
        if any("block" in ancestor.get("class", "").split() for ancestor in grid.iterancestors()):
            continue
        for card in grid.find_class("product-item"):
            if len(listing) >= LINKS_MAX:
                break
            links = card.find_class("product-item-link")
            if not links or links[0].tag != "a":
                continue
            name = " ".join(links[0].text_content().split())
            href = resolve(base, links[0].get("href"))
            if not name or not href.startswith(("https://", "http://")) or href in seen:
                continue
            seen.add(href)
            item = etree.SubElement(listing, "li")
            etree.SubElement(item, "a", href=href).text = name
            for field in ("price-box", "stock"):
                if nodes := card.find_class(field):
                    etree.SubElement(item, "p").text = " ".join(
                        " ".join(nodes[0].itertext()).split()
                    )
    return etree.tostring(listing, encoding="unicode", method="html") if len(listing) else ""


def html_to_markdown(
    html: str, url: str, main: MainContent | None, converter: Converter | None
) -> Converted:
    """(title, Markdown) for one page.

    Without a converter the selected HTML stays as it is (HTML is valid Markdown);
    without a main-content engine the whole page is converted with the converter's
    own boilerplate removal.
    """
    budget.check_size(html)
    page = _Page(html, url)
    html = page.cleaned()
    base = page.base

    def result(md: str, source: str, whole: bool = False) -> Converted:
        budget.check_size(md)
        blocks = tuple(generic_blocks(source, base, page.warnings))
        return Converted(page.title, md, whole, blocks, tuple(page.warnings))

    def whole_page() -> Converted:
        assert converter is not None
        md = absolute_links(converter.convert_page(html, base), base, page.warnings)
        return result(md, html, True)

    if converter is None:
        selected = main.select(html, url) if main is not None else html
        return result(absolute_links(selected, base, page.warnings), selected)
    if main is None:
        return whole_page()
    selected = flatten_pre(main.select(html, url))
    md = absolute_links(converter.convert(selected, base), base, page.warnings)
    if lost_too_many(*_loss(page.anchors, md, base)):
        return whole_page()
    if cards := _product_cards(html, md, base):
        products = absolute_links(converter.convert(cards, base), base, page.warnings)
        return result(f"{md.rstrip()}\n\n{products}".lstrip(), f"{selected}\n{cards}")
    return result(md, selected)
