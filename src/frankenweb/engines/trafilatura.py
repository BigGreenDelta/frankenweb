"""trafilatura as the main-content step (plan 8.1): page HTML in, main-content HTML
out. The converter bake-off (bench/convert) kept it as the default; the core's
converter turns its HTML into Markdown.
"""

import re

from lxml.html import HtmlElement

from .base import EngineContext, Health

_BUTTON = re.compile(r"<button\b", re.IGNORECASE)
_VALUE_BUTTONS = (
    "(//p[preceding-sibling::*[1][self::p and normalize-space()"
    " and string-length(normalize-space()) <= 40]]"
    " | //dd[preceding-sibling::*[1][self::dt or self::dd]])"
    "/button[not(ancestor-or-self::*[self::nav or self::form or @hidden or @aria-hidden='true'])]"
)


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

        source = html
        if _BUTTON.search(html) and (root := trafilatura.load_html(html)) is not None:
            _keep_button_values(root)
            source = root
        return (
            trafilatura.extract(
                source,
                output_format="html",
                include_links=True,
                include_tables=True,
                include_comments=False,
                favor_recall=True,
            )
            or ""
        )
