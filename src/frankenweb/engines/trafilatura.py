"""trafilatura as the main-content step and HTML to Markdown converter.

S2 runs a bake-off for the converter; this is the starting default.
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
        md = self.markdown(
            "<html><title>t</title><body><p>hello world</p></body></html>",
            "https://example.invalid/",
        )
        return Health("hello world" in md)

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

    def markdown(self, html: str, url: str) -> str:
        """Select and convert in one pass, for chains.to_markdown until S2.4. Not part
        of the MainContent protocol."""
        import trafilatura

        # No url= here: trafilatura resolves links against the host root, so
        # "#part" and "../x.html" lose the page path (B2). The core resolves them
        # against the page URL (chains.absolute_links).
        return (
            trafilatura.extract(
                html,
                output_format="markdown",
                include_links=True,
                include_tables=True,
                include_comments=False,
                favor_recall=True,
            )
            or ""
        )
