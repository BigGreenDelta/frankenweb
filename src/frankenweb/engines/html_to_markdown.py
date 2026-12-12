"""html-to-markdown as the one HTML to Markdown converter (plan 8.1).

The converter bake-off (bench/convert/RESULTS.md) chose it: the best structure on
the same main-content HTML, B2 fixed by base_url, and a Rust core at about 1 ms a
page. The core never imports the library; it calls this engine through the
Converter role.
"""

from .base import EngineContext, Health


class Converter:
    caps = frozenset({"converter"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version

    async def start(self) -> None:
        import html_to_markdown  # noqa: F401

    async def stop(self) -> None:
        return None

    async def health(self) -> Health:
        md = self.convert('<h2>Hi</h2><p><a href="#x">hello</a> world</p>', "https://h.invalid/a")
        return Health("## Hi" in md and "(https://h.invalid/a#x)" in md)

    @staticmethod
    def _options(base_url: str, page: bool):  # noqa: ANN205 - library type, imported lazily
        import html_to_markdown as h

        pre = None
        if page:
            pre = h.PreprocessingOptions(
                enabled=True,
                preset=h.PreprocessingPreset.AGGRESSIVE,
                remove_navigation=True,
                remove_forms=True,
            )
        return h.ConversionOptions(
            heading_style="atx",
            skip_images=True,
            extract_metadata=False,
            preprocessing=pre,
            base_url=base_url or None,
        )

    def convert(self, html: str, base_url: str) -> str:
        """Main-content HTML to Markdown, ATX headings, links resolved against base_url."""
        import html_to_markdown as h

        return h.convert(html, self._options(base_url, page=False)).content or ""

    def convert_page(self, html: str, base_url: str) -> str:
        """A whole page, with the library's aggressive preprocessing (navigation and
        forms out) as the main-content step: bench/convert's h2m-aggressive row."""
        import html_to_markdown as h

        return h.convert(html, self._options(base_url, page=True)).content or ""
