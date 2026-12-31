"""Convert the reader's HTML to Markdown and typed blocks.

Resolve links against the page base, flatten nested code fences and put
separate modal notices after the content. Storefront markup can carry stock
and price information that has no corresponding text in the page.
"""

import json
import re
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
TITLE_MAX = 1024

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
    """Read the title and validate the base URL and link targets in one pass."""

    def __init__(self, html: str, url: str) -> None:
        super().__init__()
        self.warnings: list[str] = []
        self.base = url
        self._based = False
        self.title = ""
        self._title: str | None = None
        self._html = html
        self._line = 1
        self._offset = 0
        self._edits: list[tuple[int, int, str]] = []
        self.feed(html)
        self.close()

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
            href = dict(attrs).get("href")
            if href and not resolve(self.base, href, self.warnings):
                self._replace("<a>")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._title is not None:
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
                return
        if self._title is not None:
            self._title += data[: TITLE_MAX - len(self._title)]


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


def _flat(markdown: str) -> str:
    """Markdown text with link targets cut out, whitespace collapsed."""
    return " ".join(re.sub(r"\]\([^()]*\)", "]", markdown).split())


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
        # The reader will see the page and the external notices separately.
        reader.unmask_page(root, primary)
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
    """Keep storefront fields such as sold-out states declared only by a class."""
    storefront = ("woocommerce" in html and "product-title" in html) or any(
        marker in html
        for marker in (
            "woocommerce-loop-product__title",
            "product-grid",
            "product-item__title",
            "product-item-meta__title",
        )
    )
    if not storefront:
        return ""
    try:
        root = fromstring(html)
    except etree.ParserError, ValueError:
        return ""
    listing = etree.Element("ul")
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
        item = etree.SubElement(listing, "li")
        etree.SubElement(item, "a", href=href).text = name
        for field in fields:
            etree.SubElement(item, "p").text = field
        recovered.add(href)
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

    if converter is None:
        selected = main.select(html, url) if main is not None else html
        return result(absolute_links(selected, base, page.warnings), selected)
    if main is None:
        md = absolute_links(converter.convert_page(html, base), base, page.warnings)
        return result(md, html, True)
    selected = flatten_pre(main.select(html, url))
    md = absolute_links(converter.convert(selected, base), base, page.warnings)
    source = selected if isinstance(main, reader.MainContent) else html
    if cards := _product_cards(source, md, base):
        products = absolute_links(converter.convert(cards, base), base, page.warnings)
        return result(f"{md.rstrip()}\n\n{products}".lstrip(), f"{selected}\n{cards}")
    return result(md, selected)


def _page_blocks(html: str, source: str, url: str, page: _Page) -> tuple[Block, ...]:
    blocks = generic_blocks(source, page.base, page.warnings)
    content_images = next((block for block in blocks if isinstance(block, Images)), None)
    if images := product_images(html, url, page.base, content_images):
        return (*[block for block in blocks if not isinstance(block, Images)], images)
    return tuple(blocks)
