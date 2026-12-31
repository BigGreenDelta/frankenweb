"""HTML to Markdown for every engine (plan 8.1): main content, then one converter.

    page HTML -> MainContent.select -> flatten nested <pre> -> Converter.convert

around which the core adds what the converter bake-off (bench/convert/RESULTS.md)
found it needs:

- Title: the page's <title>. The Markdown format carries it in the front matter
  (plan 8.3), so a page whose only heading is its <title> still names itself.
- Nested <pre>: some main-content HTML nests <pre><pre>, and any converter then
  fences the code twice. Inner <pre> tags are dropped first.
- Other selectors: on a page like a news front page, a selector can keep
  the text of the items but drop their links. When many links are lost that way
  (links_lost), the whole page goes through the converter's own boilerplate
  removal instead (Converter.convert_page), which keeps them.
- Product grids: restore omitted cards and prices from storefront markup.
- Modal dialogs outside a single main or article follow the body.
- Links: resolved against the page URL, or its <base href> when it sets one (B2).
"""

import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from lxml import etree
from lxml.html import HtmlElement, document_fromstring, fromstring

from ..engines import reader
from ..engines.base import Converter, MainContent
from . import budget
from .blocks import LINKS_MAX, generic_blocks
from .normalise import absolute_links, link_targets
from .page_images import product_images
from .types import Block, Images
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
_WOO_RAILS = ".related.products, .upsells.products, .up-sells.products, .cross-sells"
_SHOPIFY_RAILS = (
    "product-recommendations, .product-recommendations, .related-products, .complementary-products"
)


@dataclass(frozen=True)
class Converted:
    title: str
    markdown: str
    whole_page: bool = False  # the full-page converter made this Markdown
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
        self.frame_data = False
        self.feed(html)
        self.close()
        self._end_anchor()

    def _replace(self, replacement: str, length: int | None = None) -> None:
        # Even the selector can discard the entire article on a malformed base.
        # Use parser positions so comments and script literals stay intact.
        line, col = self.getpos()
        while self._line < line:
            self._offset = self._html.index("\n", self._offset) + 1
            self._line += 1
        start = self._offset + col
        if length is None:
            length = len(self.get_starttag_text() or "")
        self._edits.append((start, start + length, replacement))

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
                self._replace("")
        elif tag == "a":
            self._end_anchor()
            if len(self.anchors) < ANCHORS_MAX:
                href = dict(attrs).get("href") or ""
                if href and not resolve(self.base, href, self.warnings):
                    self._replace("<a>")
                    href = ""
                self._anchor = href, ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._end_anchor()
        elif tag == "title" and self._title is not None:
            self.title = " ".join(self._title.split())
            self._title = None

    def handle_data(self, data: str) -> None:
        # Python's HTML parser delivers a noframes body as one raw text node.
        # Remove JSON before either reader sees it, keeping legacy fallback prose.
        if self.cdata_elem == "noframes" and data.lstrip().startswith(("{", "[")):
            try:
                json.loads(data)
            except ValueError, RecursionError:
                pass
            else:
                self._replace("", len(data))
                self.frame_data = True
                return
        if self._title is not None:
            self._title += data[: TITLE_MAX - len(self._title)]
        if self._anchor:
            href, text = self._anchor
            self._anchor = href, text + data[: TITLE_MAX - len(text)]


def markdown_alternate(html: str, url: str) -> str:
    """Find a same-origin Markdown representation declared in the page head."""
    if not re.search("text/markdown", html, re.I):
        return ""
    try:
        head = fromstring(html).find("head")
    except etree.ParserError, ValueError:
        return ""
    if head is None:
        return ""
    base_tag = head.find("base[@href]")
    base = (resolve(url, base_tag.get("href")) or url) if base_tag is not None else url
    origin = urlsplit(url)
    for link in head.iterfind("link"):
        if "alternate" not in link.get("rel", "").lower().split():
            continue
        if link.get("type", "").partition(";")[0].strip().lower() != "text/markdown":
            continue
        target = resolve(base, link.get("href"))
        parts = urlsplit(target)
        if parts.path.rsplit("/", 1)[-1].lower() in {"llms.txt", "llms-full.txt"}:
            continue
        if target and target != url and parts[:2] == origin[:2] and parts.username is None:
            return target
    return ""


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


def _split_page(html: str) -> tuple[str, str]:
    """Separate page notices from a single main or article and remove recommendation rails."""
    woo = "woocommerce" in html and any(
        rail in html for rail in ("related", "upsells", "up-sells", "cross-sells")
    )
    shopify = "product-recommendations" in html or (
        "shopify" in html and ("related-products" in html or "complementary-products" in html)
    )
    cookiebot = "CybotCookiebotDialog" in html
    modal = "aria-modal" in html or "<dialog" in html
    if not (woo or shopify or cookiebot or modal):
        return html, ""
    try:
        # Keep fragments readable after detaching a modal leaves just one main.
        root = document_fromstring(html) if modal else fromstring(html)
    except etree.ParserError, ValueError:
        return html, ""
    dialogs = []
    if modal and len(primary := reader.landmarks(root)) == 1:
        main = primary[0]
        wrappers = set(main.iterancestors())
        for node in root.cssselect(
            "dialog,[role=dialog][aria-modal=true],[role=alertdialog][aria-modal=true]"
        ):
            ancestors = list(node.iterancestors())
            # A nested dialog already left with its parent.
            if root not in ancestors or main in ancestors or node in wrappers or node is main:
                continue
            if any(
                part.tag == "template" or reader.unavailable(part) for part in (node, *ancestors)
            ):
                continue
            dialogs.append(etree.tostring(node, encoding="unicode", method="html", with_tail=False))
            node.drop_tree()
    rails = (root.cssselect(_WOO_RAILS) if woo else []) + (
        root.cssselect(_SHOPIFY_RAILS) if shopify else []
    )
    if cookiebot:
        rails.extend(root.cssselect("#CybotCookiebotDialog"))
    if not rails and not dialogs:
        return html, ""
    for rail in rails:
        if rail.getparent() is not None:
            rail.drop_tree()
    return etree.tostring(root, encoding="unicode", method="html"), "\n".join(dialogs)


def _card_fields(card: HtmlElement) -> list[str]:
    fields = []
    previous_prices = []
    for node in card.cssselect(".price, .stock, .product-item__inventory"):
        # Dawn renders both price states and hides the inactive one in CSS.
        active_price = (
            ".price__sale"
            if "price--on-sale" in node.get("class", "").split()
            else ".price__regular"
        )
        active = node.cssselect(active_price)
        field = active[0] if active else node
        for hidden in field.cssselect(".visually-hidden, .screen-reader-text"):
            hidden.drop_tree()
        if "price--compare" in node.get("class", "").split():
            if text := _field_text(field):
                previous_prices.append(f"was {text}")
            continue
        for previous in field.cssselect("s, del"):
            if text := _field_text(previous):
                previous_prices.append(f"was {text}")
            previous.drop_tree()
        text = _field_text(field)
        if text:
            fields.append(text)
    fields.extend(previous_prices)
    if "product-item--sold-out" in card.get("class", "").split():
        fields.append("Sold out")
    return fields


def _field_text(field: HtmlElement) -> str:
    text = " ".join(" ".join(field.itertext()).split())
    return re.sub(r"([$£€])\s+(?=\d)", r"\1", text)


def toyota_product_search(
    html: str, url: str, converter: Converter
) -> tuple[Converted, tuple[tuple[str, str], ...] | None] | None:
    """Read the Mobex WooCommerce search loop and its explicit empty state."""
    parts = urlsplit(url)
    if parts.hostname not in {"toyotadirectparts.co.uk", "www.toyotadirectparts.co.uk"}:
        return None
    query = parse_qs(parts.query)
    if "s" not in query or not (parts.path == "/shop/" or query.get("post_type") == ["product"]):
        return None
    page = _Page(html, url)
    try:
        root = fromstring(page.cleaned())
    except etree.ParserError, ValueError:
        return Converted(page.title, ""), None

    listing = etree.Element("ul")
    entries: dict[str, str] = {}
    for card in root.cssselect("#loop-products > li.product")[:LINKS_MAX]:
        links = [
            (resolve(page.base, link.get("href")), _field_text(link))
            for link in card.cssselect("a[href*='/product/']:not(.button)")
        ]
        href, name = max(links, key=lambda link: len(link[1]), default=("", ""))
        if not name or not href.startswith(("https://", "http://")) or href in entries:
            continue
        entries[href] = name
        item = etree.SubElement(listing, "li")
        etree.SubElement(item, "a", href=href).text = name
        fields = dict.fromkeys(_card_fields(card))
        classes = card.get("class", "").split()
        for marker, label in (
            ("instock", "In stock"),
            ("outofstock", "Out of stock"),
            ("onbackorder", "Available on backorder"),
        ):
            if marker in classes:
                fields.setdefault(label)
        for field in fields:
            etree.SubElement(item, "p").text = field

    if entries:
        source = etree.tostring(listing, encoding="unicode", method="html")
        md = absolute_links(converter.convert(source, page.base), page.base, page.warnings)
        blocks = tuple(generic_blocks(source, page.base, page.warnings))
        return Converted(page.title, md, blocks=blocks, warnings=tuple(page.warnings)), tuple(
            (name, href) for href, name in entries.items()
        )
    if root.cssselect("body.woocommerce.search-no-results.post-type-archive-product"):
        return Converted(page.title, "No products matched your search."), ()
    return Converted(page.title, ""), None


def _storefront_cards(root: HtmlElement, base: str) -> Iterator[tuple[str, str, list[str]]]:
    if root.cssselect(
        "body.template-product, body.single-product, body.single-post, body.blog, "
        "h1.product-meta__title"
    ):
        return
    layouts = (
        (
            "ul.products > li.product, .tax-product_cat .woocommerce .product.type-product",
            ".woocommerce-loop-product__title, h2.product-title, h3.product-title",
            f".single-product, {_WOO_RAILS}",
        ),
        (
            "#product-grid > .grid__item, .product-list__inner > .product-item, "
            ".product-list > .product-item",
            ".card__heading a, a.product-item__title, a.product-item-meta__title",
            f".template-product, recently-viewed-products, .recently-viewed-products, "
            f"{_SHOPIFY_RAILS}",
        ),
    )
    for cards, titles, rails in layouts:
        excluded = set(root.cssselect(rails))
        for card in root.cssselect(cards):
            if any(ancestor in excluded for ancestor in card.iterancestors()):
                continue
            matches = card.cssselect(titles)
            if not matches:
                continue
            title = matches[0]
            link = (
                title
                if title.tag == "a"
                else next(title.iterdescendants("a"), next(title.iterancestors("a"), None))
            )
            if link is None:
                continue
            href = resolve(base, link.get("href"))
            name = " ".join(title.text_content().split())
            if name and href.startswith(("https://", "http://")):
                yield href, name, _card_fields(card)


def _linked_text(markdown: str) -> dict[str, list[str]]:
    """Collect text beside each link and before the next linked line."""
    by_link: dict[str, list[str]] = {}
    targets: list[str] = []
    lines: list[str] = []
    for line in markdown.splitlines():
        if links := link_targets(line):
            text = _flat(" ".join(lines))
            for target in targets:
                by_link.setdefault(target, []).append(text)
            targets = links
            lines = []
        lines.append(line)
    text = _flat(" ".join(lines))
    for target in targets:
        by_link.setdefault(target, []).append(text)
    return by_link


def _product_cards(html: str, markdown: str, base: str) -> str:
    """Recover linked products that the main-content selection left out."""
    magento = "product-items" in html and "product-item-link" in html
    storefront = ("woocommerce" in html and "product-title" in html) or any(
        marker in html
        for marker in (
            "woocommerce-loop-product__title",
            "product-grid",
            "product-item__title",
            "product-item-meta__title",
        )
    )
    if not (magento or storefront):
        return ""
    try:
        root = fromstring(html)
    except etree.ParserError, ValueError:
        return ""
    seen = set(link_targets(markdown))
    listing = etree.Element("ul")

    def add(href: str, name: str, fields: list[str]) -> None:
        item = etree.SubElement(listing, "li")
        etree.SubElement(item, "a", href=href).text = name
        for field in fields:
            etree.SubElement(item, "p").text = field

    if storefront:
        linked = _linked_text(markdown)
        recovered: set[str] = set()
        for href, name, fields in _storefront_cards(root, base):
            if len(listing) >= LINKS_MAX:
                break
            if href in recovered or any(
                name in text and all(field.removeprefix("was ") in text for field in fields)
                for text in linked.get(href, [])
            ):
                continue
            add(href, name, fields)
            recovered.add(href)
        seen.update(recovered)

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
            add(
                href,
                name,
                [
                    " ".join(" ".join(nodes[0].itertext()).split())
                    for field in ("price-box", "stock")
                    if (nodes := card.find_class(field))
                ],
            )
    return etree.tostring(listing, encoding="unicode", method="html") if len(listing) else ""


def _linked_fields(anchors: list[tuple[str, str]]) -> bool:
    """Do distinct fields link to the same item, as in a name and a price?"""
    seen: dict[str, str] = {}
    for href, text in anchors:
        if not href or href.startswith(("#", "javascript:")):
            continue
        label = " ".join(text.split())
        if label and seen.setdefault(href, label) != label:
            return True
    return False


def _keeps_words(markdown: str, whole: str) -> bool:
    selected = Counter(re.findall(r"\w+", _flat(markdown)))
    kept = Counter(re.findall(r"\w+", _flat(whole)))
    if not (missing := selected - kept):
        return True
    # Selection can join a price to its label ("99Learn"). Count the separated
    # parts only against words not already needed elsewhere in the selection.
    parts = Counter(part for word in missing.elements() for part in re.findall(r"\d+|\w+", word))
    return parts <= kept - selected


def html_to_markdown(
    html: str, url: str, main: MainContent | None, converter: Converter | None
) -> Converted:
    """(title, Markdown) for one page.

    Without a converter the selected HTML stays as it is (HTML is valid Markdown);
    without a main-content engine the whole page is converted with the converter's
    own boilerplate removal.
    """
    budget.check_size(html)
    html, dialogs = _split_page(html)
    page = _Page(html, url)
    html = page.cleaned()
    base = page.base

    def result(md: str, source: str, whole: bool = False) -> Converted:
        if dialogs:
            popup = _Page(dialogs, base)
            page.warnings.extend(popup.warnings)
            notice = popup.cleaned()
            if isinstance(main, reader.MainContent):
                notice = flatten_pre(main.select(notice, base))
            text = converter.convert(notice, base) if converter is not None else notice
            md = f"{md.rstrip()}\n\n{absolute_links(text, base, page.warnings)}".lstrip()
            source += "\n" + notice
        budget.check_size(md)
        blocks = _page_blocks(html, source, url, page)
        return Converted(page.title, md, whole, blocks, tuple(page.warnings))

    def whole_page() -> Converted:
        assert converter is not None
        md = absolute_links(converter.convert_page(html, base), base, page.warnings)
        return result(md, html, True)

    if converter is None:
        selected = main.select(html, url) if main is not None else html
        return result(absolute_links(selected, base, page.warnings), selected)
    # Keep names and prices split across widget links in document order.
    native = isinstance(main, reader.MainContent)
    if main is None or (not native and page.frame_data and _linked_fields(page.anchors)):
        return whole_page()
    if "productpagewrapper" in html and urlsplit(url).hostname in {
        "laptopsdirect.co.uk",
        "www.laptopsdirect.co.uk",
    }:
        root = fromstring(html)
        panels = root.cssselect(
            "#productpagewrapper #ProductTitle h1, #productpagewrapper #topcontent,"
            " #productpagewrapper #productpagebottom"
        )
        if len(panels) == 3:
            source = "".join(
                etree.tostring(node, encoding="unicode", method="html") for node in panels
            )
            md = absolute_links(converter.convert_page(source, base), base, page.warnings)
            return result(md, source)
    selected = flatten_pre(main.select(html, url))
    md = absolute_links(converter.convert(selected, base), base, page.warnings)
    if not native and lost_too_many(*_loss(page.anchors, md, base)):
        return whole_page()
    if dialogs and not native:
        # The full page can restore listing details but drop text in tab panels.
        whole = whole_page()
        if _keeps_words(md, whole.markdown):
            return whole
    if cards := _product_cards(selected if native else html, md, base):
        products = absolute_links(converter.convert(cards, base), base, page.warnings)
        return result(f"{md.rstrip()}\n\n{products}".lstrip(), f"{selected}\n{cards}")
    return result(md, selected)


def recover_rendered_main(
    html: str, url: str, converter: Converter, markdown: str
) -> Converted | None:
    """Retry a sparse render inside its declared main content with the full-page converter."""
    html, dialogs = _split_page(html)
    if dialogs:
        # Retrying just the main region would drop the notice.
        return None
    page = _Page(html, url)
    try:
        root = fromstring(page.cleaned())
    except etree.ParserError, ValueError:
        return None
    regions = root.cssselect("main, [role=main]") or root.cssselect("section.page-content")
    if len(regions) != 1:
        return None
    region = regions[0]
    if any(reader.unavailable(node) for node in (region, *region.iterancestors())):
        return None
    for node in list(region.iterdescendants()):
        if not isinstance(node.tag, str):
            continue
        if node.tag in ("nav", "aside", "footer", "form", "template") or reader.unavailable(node):
            node.drop_tree()
    source = etree.tostring(region, encoding="unicode", method="html")
    md = absolute_links(converter.convert_page(source, page.base), page.base, page.warnings)
    budget.check_size(md)
    if len(_flat(md)) <= len(_flat(markdown)):
        return None
    blocks = _page_blocks(html, source, url, page)
    return Converted(page.title, md, blocks=blocks, warnings=tuple(page.warnings))


def _page_blocks(html: str, source: str, url: str, page: _Page) -> tuple[Block, ...]:
    blocks = generic_blocks(source, page.base, page.warnings)
    content_images = next((block for block in blocks if isinstance(block, Images)), None)
    if images := product_images(html, url, page.base, content_images):
        return (*[block for block in blocks if not isinstance(block, Images)], images)
    return tuple(blocks)
