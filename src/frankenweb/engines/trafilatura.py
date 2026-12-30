"""trafilatura as the main-content step (plan 8.1): page HTML in, main-content HTML
out. The converter bake-off (bench/convert) kept it as the default; the core's
converter turns its HTML into Markdown.
"""

from lxml.html import HtmlElement

from .base import EngineContext, Health

_VALUE_BUTTONS = (
    "(//p[preceding-sibling::*[1][self::p and normalize-space()"
    " and string-length(normalize-space()) <= 40]]"
    " | //dd[preceding-sibling::*[1][self::dt or self::dd]])"
    "/button[not(ancestor-or-self::*[self::nav or self::form or @hidden or @aria-hidden='true'])]"
)
_TEXT_ROWS = (
    "//div[div[not(normalize-space())] or */div[not(normalize-space())] or i or svg]"
    "[not(ancestor-or-self::*[self::nav or self::form or @role='banner' or @role='menu'"
    " or @hidden or @aria-hidden='true'])]"
    "[not(.//*[@hidden or @aria-hidden='true'][normalize-space()])]"
)


def _keep_text_rows(root: HtmlElement) -> None:
    """Trafilatura skips div text once it finds enough prose. Treat a row of
    plain fields beside an empty icon as one paragraph, with spaces between fields.
    """
    for row in root.xpath(_TEXT_ROWS):
        fields = row.xpath("./*[normalize-space()]")
        if len(fields) >= 2 and all(
            field.tag in {"div", "span"}
            and not field.xpath(".//*[not(self::span) and normalize-space()]")
            for field in fields
        ):
            row.tag = "p"
            for field in fields[:-1]:
                field.tail = " " + (field.tail or "")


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
        _keep_text_rows(root)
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
