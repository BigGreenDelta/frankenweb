"""The candidate pipelines: a main-content step plus an HTML to Markdown converter.

Each library is imported inside its own function, so one missing or broken
candidate never stops the others, and the worker only loads what it runs.
Mozilla Readability and Defuddle are JavaScript; they run in node through
js/run.mjs.
"""

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

HERE = Path(__file__).resolve().parent
JS_RUNNER = HERE / "js" / "run.mjs"

type Convert = Callable[[str, str], str]  # (html, url) -> markdown


class PageResult(TypedDict):
    out: str  # Markdown (or, inside run_node for readability, the article HTML)
    seconds: list[float]  # one timing per timed run
    error: str


@dataclass(frozen=True)
class Pipeline:
    name: str
    main: str  # the main-content step
    converter: str  # the HTML to Markdown step
    packages: tuple[str, ...]  # PyPI or npm packages whose versions the report shows
    licence: str  # SPDX of every package the pipeline needs, joined with " + "
    note: str = ""


# ---------------------------------------------------------------- converters


def h2m(html: str, url: str = "") -> str:
    """html-to-markdown (Rust core): ATX headings, no images, links resolved against the URL."""
    import html_to_markdown as h

    opts = h.ConversionOptions(
        heading_style="atx", skip_images=True, extract_metadata=False, base_url=url or None
    )
    return h.convert(html, opts).content or ""


def h2m_aggressive(html: str, url: str) -> str:
    """html-to-markdown with its own aggressive preprocessing as the main-content step."""
    import html_to_markdown as h

    pre = h.PreprocessingOptions(
        enabled=True,
        preset=h.PreprocessingPreset.AGGRESSIVE,
        remove_navigation=True,
        remove_forms=True,
    )
    opts = h.ConversionOptions(
        heading_style="atx",
        skip_images=True,
        extract_metadata=False,
        preprocessing=pre,
        base_url=url or None,
    )
    return h.convert(html, opts).content or ""


NON_CONTENT = ("script", "style", "noscript", "template")


def mdify(html: str, url: str = "") -> str:
    """markdownify with ATX headings. Script, style and similar elements are removed
    first: markdownify's strip option drops only the tag and keeps its text."""
    from bs4 import BeautifulSoup
    from markdownify import MarkdownConverter

    soup = BeautifulSoup(html, "html.parser")
    for el in soup.find_all(NON_CONTENT):
        el.decompose()
    return MarkdownConverter(heading_style="ATX", strip=["img"]).convert_soup(soup)


def h2t(html: str, url: str) -> str:
    import html2text

    conv = html2text.HTML2Text(baseurl=url, bodywidth=0)
    conv.ignore_images = True
    return conv.handle(html)


# ---------------------------------------------------------------- main content


def readability_lxml(html: str, url: str) -> str:
    from readability import Document

    return Document(html, url=url).summary(html_partial=True)


def trafilatura_md(html: str, url: str) -> str:
    """trafilatura end to end, with the options the router's http tier uses today."""
    import trafilatura

    out = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_images=False,
        favor_recall=True,
    )
    return out or ""


def trafilatura_html(html: str, url: str) -> str:
    import trafilatura

    out = trafilatura.extract(
        html,
        url=url,
        output_format="html",
        include_links=True,
        include_tables=True,
        include_images=False,
        favor_recall=True,
    )
    return out or ""


def resiliparse_html(html: str, url: str) -> str:
    from resiliparse.extract.html2text import extract_plain_text
    from resiliparse.parse.html import HTMLTree

    tree = HTMLTree.parse(html)
    return extract_plain_text(
        tree, preserve_formatting="minimal_html", main_content=True, links=True
    )


def htomd_md(html: str, url: str) -> str:
    import htomd

    return htomd.convert(html, url=url)


CRAWL4AI_TARGETS = ("main", "[role=main]", "article", "#content", ".content")


def crawl4ai_md(html: str, url: str) -> str:
    """Crawl4AI's cleaning, pruning filter and Markdown generator, close to the browser tier.

    The browser tier narrows the page to main-content selectors first. Crawl4AI
    returns nothing when none of them match, so the whole body is used then.
    """
    import lxml.html
    from crawl4ai.content_filter_strategy import PruningContentFilter
    from crawl4ai.content_scraping_strategy import LXMLWebScrapingStrategy
    from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator

    doc = lxml.html.document_fromstring(html)
    targets = [t for t in CRAWL4AI_TARGETS if doc.cssselect(t)]
    scraped = LXMLWebScrapingStrategy().scrap(
        url,
        html,
        excluded_tags=["nav", "footer", "header", "aside", "form"],
        target_elements=targets or None,
    )
    gen = DefaultMarkdownGenerator(
        content_filter=PruningContentFilter(
            threshold=0.45,
            threshold_type="dynamic",
            min_word_threshold=1,
            preserve_tags=["pre", "code"],
            preserve_classes=["cm-content"],
        ),
        options={
            "citations": False,
            "body_width": 0,
            "ignore_images": True,
            "skip_internal_links": True,
        },
    )
    result = gen.generate_markdown(input_html=scraped.cleaned_html, base_url=url, citations=False)
    return result.fit_markdown or result.raw_markdown or ""


def chain(first: Convert, second: Convert) -> Convert:
    def run(html: str, url: str) -> str:
        return second(first(html, url), url)

    return run


# ---------------------------------------------------------------- registry

PIPELINES: dict[str, tuple[Pipeline, Convert | None]] = {}


def register(p: Pipeline, fn: Convert | None) -> None:
    PIPELINES[p.name] = (p, fn)


register(
    Pipeline(
        "trafilatura",
        "trafilatura",
        "trafilatura",
        ("trafilatura",),
        "Apache-2.0",
        "today's http tier settings (favor_recall, links, tables)",
    ),
    trafilatura_md,
)
register(
    Pipeline(
        "trafilatura+h2m",
        "trafilatura (html out)",
        "html-to-markdown",
        ("trafilatura", "html-to-markdown"),
        "Apache-2.0 + MIT",
    ),
    chain(trafilatura_html, h2m),
)
register(
    Pipeline(
        "trafilatura+markdownify",
        "trafilatura (html out)",
        "markdownify",
        ("trafilatura", "markdownify"),
        "Apache-2.0 + MIT",
    ),
    chain(trafilatura_html, mdify),
)
register(
    Pipeline(
        "readability-lxml+markdownify",
        "readability-lxml",
        "markdownify",
        ("readability-lxml", "markdownify"),
        "Apache-2.0 + MIT",
    ),
    chain(readability_lxml, mdify),
)
register(
    Pipeline(
        "readability-lxml+h2m",
        "readability-lxml",
        "html-to-markdown",
        ("readability-lxml", "html-to-markdown"),
        "Apache-2.0 + MIT",
    ),
    chain(readability_lxml, h2m),
)
register(
    Pipeline(
        "readability-lxml+html2text",
        "readability-lxml",
        "html2text",
        ("readability-lxml", "html2text"),
        "Apache-2.0 + GPL-3.0-or-later",
        "GPL: out of process only",
    ),
    chain(readability_lxml, h2t),
)
register(
    Pipeline(
        "mozilla-readability+h2m",
        "Mozilla Readability (node)",
        "html-to-markdown",
        ("@mozilla/readability", "jsdom", "html-to-markdown"),
        "Apache-2.0 + MIT + MIT",
        "JavaScript: needs a node worker",
    ),
    None,
)
register(
    Pipeline(
        "defuddle",
        "Defuddle (node)",
        "Defuddle",
        ("defuddle", "jsdom"),
        "MIT + MIT",
        "JavaScript: needs a node worker",
    ),
    None,
)
register(
    Pipeline(
        "resiliparse+h2m",
        "resiliparse main_content",
        "html-to-markdown",
        ("resiliparse", "html-to-markdown"),
        "Apache-2.0 + MIT",
    ),
    chain(resiliparse_html, h2m),
)
register(
    Pipeline(
        "h2m-aggressive",
        "html-to-markdown preprocessing",
        "html-to-markdown",
        ("html-to-markdown",),
        "MIT",
    ),
    h2m_aggressive,
)
register(
    Pipeline("htomd", "htomd", "htomd", ("htomd",), "MIT"),
    htomd_md,
)
register(
    Pipeline(
        "crawl4ai",
        "Crawl4AI pruning filter",
        "Crawl4AI (html2text fork)",
        ("crawl4ai",),
        "Apache-2.0 (vendors html2text code, GPL-3.0 upstream)",
        "today's browser tier",
    ),
    crawl4ai_md,
)
register(
    Pipeline(
        "h2m (whole page)",
        "none",
        "html-to-markdown",
        ("html-to-markdown",),
        "MIT",
        "baseline: no main-content step",
    ),
    h2m,
)
register(
    Pipeline(
        "markdownify (whole page)",
        "none",
        "markdownify",
        ("markdownify",),
        "MIT",
        "baseline: no main-content step",
    ),
    mdify,
)


# ---------------------------------------------------------------- node pipelines


def run_node(mode: str, pages: list[tuple[str, str, str]], repeat: int) -> dict[str, PageResult]:
    """Run js/run.mjs over (id, url, html) pages. Returns id -> {out, seconds, error}."""
    payload = json.dumps(
        {
            "mode": mode,
            "repeat": repeat,
            "pages": [{"id": i, "url": u, "html": h} for i, u, h in pages],
        }
    )
    proc = subprocess.run(
        ["node", str(JS_RUNNER)],
        input=payload,
        capture_output=True,
        text=True,
        check=False,
        timeout=1800,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"node exited {proc.returncode}: {proc.stderr.strip()[-500:]}")
    return json.loads(proc.stdout)


def run_js_pipeline(
    name: str, pages: list[tuple[str, str, str]], repeat: int
) -> dict[str, PageResult]:
    if name == "defuddle":
        return run_node("defuddle", pages, repeat)
    if name == "mozilla-readability+h2m":
        got = run_node("readability", pages, repeat)
        for page_id, res in got.items():
            if res.get("error"):
                continue
            url = next(u for i, u, _ in pages if i == page_id)
            times = []
            md = ""
            for _ in range(repeat):
                t0 = time.perf_counter()
                md = h2m(res["out"], url)
                times.append(time.perf_counter() - t0)
            res["seconds"] = [a + b for a, b in zip(res["seconds"], times, strict=True)]
            res["out"] = md
        return got
    raise KeyError(name)
