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
    "//div[count(*[normalize-space()]) >= 2]"
    "[not(ancestor-or-self::*[self::nav or self::form or self::table or self::li"
    " or @role='banner' or @role='menu' or @hidden or @aria-hidden='true'])]"
    "[not(.//*[@hidden or @aria-hidden='true'][normalize-space()])]"
)


def _keep_dates_and_captions(root: HtmlElement) -> None:
    """Trafilatura removes time and figure elements with all their text."""
    for node in root.xpath(
        "//*[self::time or self::figcaption][normalize-space()]"
        "[not(ancestor-or-self::*[@hidden or @aria-hidden='true'])]"
    ):
        if node.tag == "time":
            # Keep dates within sentences inline. Standalone dates need a paragraph
            # so they survive selection on pages with a long article.
            inline = node.iterancestors("p", "a", "h1", "h2", "h3", "h4", "h5", "h6")
            node.tag = "span" if next(inline, None) is not None else "p"
        elif (figure := node.getparent()) is not None and figure.tag == "figure":
            figure.tag = "div"
            node.tag = "div" if node.xpath(".//p") else "p"


def _keep_text_rows(root: HtmlElement) -> None:
    """Trafilatura skips div text once it finds enough prose. Treat a row of
    plain fields as one paragraph, with spaces between fields.
    """
    for row in root.xpath(_TEXT_ROWS):
        fields = row.xpath("./*[normalize-space()]")
        if all(
            field.tag in {"div", "span"}
            and not field.xpath(
                ".//*[not(self::span or self::b or self::strong) and normalize-space()]"
            )
            for field in fields
        ):
            row.tag = "p"
            for field in fields[:-1]:
                field.tail = " " + (field.tail or "")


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
        _keep_dates_and_captions(root)
        # Trafilatura serializes every code element as pre. Its inline monospace
        # tag survives selection as var, which the converter needs as code.
        inline = root.xpath("//code[not(ancestor::pre)]")
        for node in inline:
            node.tag = "hi"
            node.set("rend", "#t")
        plain = self._extract(root)
        _keep_text_rows(root)
        rows = self._extract(root)
        # More paragraphs can make trafilatura settle for a smaller part of the page.
        selected = rows if _keeps_text(plain, rows) else plain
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
