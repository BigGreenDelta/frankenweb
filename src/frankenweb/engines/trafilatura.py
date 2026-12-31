"""trafilatura as the main-content step (plan 8.1): page HTML in, main-content HTML
out. The converter bake-off (bench/convert) kept it as the default; the core's
converter turns its HTML into Markdown.
"""

import re

from lxml.html import HtmlElement

from .base import EngineContext, Health

_VALUE_BUTTONS = (
    "(//p[preceding-sibling::*[1][self::p and normalize-space()"
    " and string-length(normalize-space()) <= 40]]"
    " | //dd[preceding-sibling::*[1][self::dt or self::dd]])"
    "/button[not(ancestor-or-self::*[self::nav or self::form or @hidden or @aria-hidden='true'])]"
)
_TEXT_ROWS = (
    # Stop at the second possible field before inspecting ancestors and descendants.
    "//div[*[self::div or self::span][normalize-space()][2]]"
    "[not(ancestor-or-self::*[self::nav or self::form or self::table or self::li"
    " or @role='banner' or @role='menu' or @hidden or @aria-hidden='true'])]"
    "[not(.//*[@hidden or @aria-hidden='true'][normalize-space()])]"
)
_DATE_PARTS = {"a", "abbr", "b", "cite", "div", "em", "i", "small", "span", "strong", "time"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _keep_headings(root: HtmlElement) -> None:
    # Even one empty link makes Trafilatura discard a short wrapper as navigation.
    for link in root.xpath(
        "//a[starts-with(@href, '#') and @href != '#' and not(normalize-space() or .//img)]"
    ):
        neighbors = link.getparent(), link.getprevious(), link.getnext()
        if any(node is not None and node.tag in _HEADINGS for node in neighbors):
            box = link.getparent()
            link.drop_tree()
            # A wrapper left with only a linked heading is still pruned as navigation.
            if (
                box.tag == "div"
                and len(box) == 1
                and box[0].tag in _HEADINGS
                and not (box.text or "").strip()
                and not (box[0].tail or "").strip()
            ):
                box.drop_tag()


def _separate(part: HtmlElement) -> None:
    if not part.tail and part.getnext() is not None:
        part.tail = " "


def _keep_list_titles(root: HtmlElement) -> bool:
    """Keep a linked title and the fields below it in the same list item."""
    changed = False
    for link in root.xpath(
        "//a[@href][.//p[normalize-space()]][ancestor::li]"
        "[not(ancestor-or-self::*[self::nav or self::footer or @role='menu'"
        " or @hidden or @aria-hidden='true'])]"
    ):
        title = link.find(".//p")
        if title.text_content().strip() != link.text_content().strip():
            continue
        # A block inside a link loses its target. A div around just the link
        # gets pruned as navigation before the rest of the item is considered.
        changed = True
        title.tag = "span"
        box = link.getparent()
        if box.tag in _HEADINGS:
            box = box.getparent()
        while (
            box.tag == "div"
            and len(box) == 1
            and not (box.text or "").strip()
            and not (box[0].tail or "").strip()
        ):
            box.tag = "span"
            box = box.getparent()
        item = next(link.iterancestors("li"))
        for row in item.xpath(".//li[div[2]]"):
            for field in row.iterchildren("div"):
                field.tag = "span"
                _separate(field)
    if changed:
        # Hidden copies of a list would otherwise leave a second set of bare dates.
        for hidden in root.xpath(".//*[@hidden][.//li//a[@href]//p]"):
            hidden.drop_tree()
    return changed


def _keep_date(node: HtmlElement) -> None:
    """Keep the nearest label or sentence with the date, including nested rows."""
    if next(node.iterancestors("p", "a", "h1", "h2", "h3", "h4", "h5", "h6"), None) is not None:
        node.tag = "span"
        return
    words = node.text_content().split()
    box = next((up for up in node.iterancestors() if up.text_content().split() != words), None)
    if box is None or any(part.tag not in _DATE_PARTS for part in box.iterdescendants("*")):
        node.tag = "p"
        return
    node.tag = "span"
    part = node
    while part is not box:
        _separate(part)
        if (before := part.getprevious()) is not None:
            _separate(before)
        part = part.getparent()
    for part in box.iterdescendants("div"):
        part.tag = "span"
        _separate(part)
    if box.tag in _DATE_PARTS:
        box.tag = "p"


def _keep_dates_and_captions(root: HtmlElement) -> bool:
    """Trafilatura removes time and figure elements with all their text."""
    nodes = root.xpath(
        "(//time | //figure/figcaption)[normalize-space()]"
        "[not(ancestor-or-self::*[@hidden or @aria-hidden='true'])]"
    )
    for node in nodes:
        if re.search(r"(?:^|;)\s*display\s*:\s*none\b", node.get("style", ""), re.I):
            continue
        if node.tag == "time":
            _keep_date(node)
        else:
            node.getparent().tag = "div"
            node.tag = "div" if node.xpath(".//p") else "p"
            for part in node.iterdescendants("div", "span", "small", "cite", "li"):
                _separate(part)
    return bool(nodes)


def _keep_text_rows(root: HtmlElement) -> bool:
    """Trafilatura skips div text once it finds enough prose. Treat a row of
    plain fields as one paragraph, with spaces between fields.
    """
    changed = False
    for row in root.xpath(_TEXT_ROWS):
        fields = row.xpath("./*[normalize-space()]")
        if all(
            field.tag in {"div", "span"}
            and not field.xpath(
                ".//*[not(self::span or self::b or self::strong) and normalize-space()]"
            )
            for field in fields
        ):
            changed = True
            row.tag = "p"
            for field in fields[:-1]:
                field.tail = " " + (field.tail or "")
    return changed


def _keeps_text(old: str, new: str) -> bool:
    """Whether all text of `old` is in `new`, in the same order. Spaces do not count."""
    text = "".join(re.sub(r"<[^>]+>", "", new).split())
    at = 0
    for part in re.split(r"<[^>]+>", old):
        part = "".join(part.split())
        if (found := text.find(part, at)) < 0:
            return False
        at = found + len(part)
    return True


def _keeps_words(old: str, new: str) -> bool:
    """Whether all words of `old` are in `new`, in the same order."""
    words = iter(re.findall(r"\w+", re.sub(r"<[^>]+>", " ", new)))
    return all(word in words for word in re.findall(r"\w+", re.sub(r"<[^>]+>", " ", old)))


def _keep_button_values(root: HtmlElement) -> None:
    """Keep text from buttons that occupy a label/value row's entire value."""
    for button in root.xpath(_VALUE_BUTTONS):
        value = button.getparent()
        if (
            len(value) == 1
            and not (value.text or "").strip()
            and not (button.tail or "").strip()
            and button.get("type", "button").strip().lower() == "button"
        ):
            # Trafilatura removes buttons with their contents during cleaning.
            button.drop_tag()


class MainContent:
    caps = frozenset({"main_content"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version

    async def start(self) -> None:
        import trafilatura  # noqa: F401

    async def stop(self) -> None:
        return None

    async def health(self) -> Health:
        html = self.select(
            "<html><title>t</title><body><p>hello world</p></body></html>",
            "https://example.invalid/",
        )
        return Health("hello world" in html)

    def select(self, html: str, url: str) -> str:
        """The main content as HTML, links and tables kept (plan section 7).

        No url=: links stay as written, for the core to resolve against the page
        URL (B2).
        """
        import trafilatura

        root = trafilatura.load_html(html)
        if root is None:
            return ""
        _keep_button_values(root)
        _keep_headings(root)
        # Trafilatura serializes every code element as pre. Its inline monospace
        # tag survives selection as var, which the converter needs as code.
        inline = [
            node
            for node in root.xpath("//code[not(ancestor::pre) and not(.//pre or .//br)]")
            if "\n" not in node.text_content().strip() or node.xpath("ancestor::p")
        ]
        for node in inline:
            node.tag = "hi"
            node.set("rend", "#t")
        # More paragraphs can make trafilatura settle for a smaller part of the page.
        selected = self._extract(root)
        if _keep_text_rows(root):
            rows = self._extract(root)
            if _keeps_text(selected, rows):
                selected = rows
        if _keep_dates_and_captions(root):
            dated = self._extract(root)
            if _keeps_words(selected, dated):
                selected = dated
        if _keep_list_titles(root):
            linked = self._extract(root)
            if _keeps_text(selected, linked):
                selected = linked
        if inline:
            selected = selected.replace("<var>", "<code>").replace("</var>", "</code>")
        return selected

    def _extract(self, root: HtmlElement) -> str:
        import trafilatura

        return (
            trafilatura.extract(
                root,
                output_format="html",
                include_links=True,
                include_tables=True,
                include_comments=False,
                favor_recall=True,
            )
            or ""
        )
