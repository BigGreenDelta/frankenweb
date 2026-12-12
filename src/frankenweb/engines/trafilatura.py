"""trafilatura as the main-content step (plan 8.1): page HTML in, main-content HTML
out. The converter bake-off (bench/convert) kept it as the default; the core's
converter turns its HTML into Markdown.
"""

from .base import EngineContext, Health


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

        return (
            trafilatura.extract(
                html,
                output_format="html",
                include_links=True,
                include_tables=True,
                include_comments=False,
                favor_recall=True,
            )
            or ""
        )
