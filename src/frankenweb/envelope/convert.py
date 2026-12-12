"""HTML to Markdown for every engine (plan 8.1): main content, then one converter.

    page HTML -> MainContent.select -> flatten nested <pre> -> Converter.convert

around which the core adds what the converter bake-off (bench/convert/RESULTS.md)
found it needs:

- Title: the page's <title>. The Markdown format carries it in the front matter
  (plan 8.3), so a page whose only heading is its <title> still names itself.
- Nested <pre>: some main-content HTML nests <pre><pre>, and any converter then
  fences the code twice. Inner <pre> tags are dropped first.
- Listing pages: on a page like a news front page, main-content selection keeps
  the text of the items but drops their links. When many links lost that way
  (links_lost), the whole page goes through the converter's own boilerplate
  removal instead (Converter.convert_page), which keeps them.
- Links: resolved against the page URL, or its <base href> when it sets one (B2).
"""

import html as htmllib
import re
from dataclasses import dataclass
from urllib.parse import urljoin

from ..engines.base import Converter, MainContent
from .blocks import generic_blocks
from .normalise import absolute_links, link_targets
from .types import Block

_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_BASE_HREF = re.compile(r"<base\s[^>]*href=[\"']([^\"']+)[\"']", re.I)
_PRE_TAG = re.compile(r"<(/?)pre\b[^>]*>", re.I)

# Link-loss fallback (see links_lost). Measured on the corpus (PR notes): the
# listing page loses 84 of the 84 links whose text it kept; the worst article loses
# 43 of 267 (16 %), the worst short page 7 of 11.
LOST_MIN = 20  # at least this many links lost ...
LOST_SHARE = 0.5  # ... and at least this share of the links whose text was kept
ANCHOR_MIN_CHARS = 12  # shorter anchor texts ("next", "1", "reply") prove nothing


@dataclass(frozen=True)
class Converted:
    title: str
    markdown: str
    whole_page: bool = False  # the link-loss fallback made this Markdown
    # Generic typed blocks (blocks.generic_blocks) of the HTML the Markdown came from:
    # the selection, or the whole page when the fallback ran.
    blocks: tuple[Block, ...] = ()


def page_title(html: str) -> str:
    """The page's <title>, unescaped, whitespace collapsed; "" when it has none."""
    m = _TITLE.search(html)
    return " ".join(htmllib.unescape(m.group(1)).split()) if m else ""


def base_url(html: str, page_url: str) -> str:
    """What relative links resolve against: <base href> when the page sets one."""
    m = _BASE_HREF.search(html[:20000])
    return urljoin(page_url, htmllib.unescape(m.group(1))) if m else page_url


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


_ANCHOR = re.compile(r"<a\b([^>]*)>(.*?)</a\s*>", re.I | re.S)
_HREF = re.compile(r"""\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_TAG = re.compile(r"<[^>]*>")
ANCHORS_MAX = 5000  # anchors looked at per page: bounds the scan on huge pages


def anchors(html: str) -> list[tuple[str, str]]:
    """(href, text) of the page's <a> elements, text without tags, unescaped.

    A regular expression, not a parser: about ten times faster on a 2 MB shop page,
    and exact enough for counting (links_lost). Nested or unclosed <a> are skipped.
    """
    found = []
    for m in _ANCHOR.finditer(html):
        h = _HREF.search(m.group(1))
        href = htmllib.unescape(next(g for g in h.groups() if g is not None)) if h else ""
        found.append((href, htmllib.unescape(_TAG.sub("", m.group(2)))))
        if len(found) >= ANCHORS_MAX:
            break
    return found


def _flat(markdown: str) -> str:
    """Markdown text with link targets cut out, whitespace collapsed."""
    return " ".join(re.sub(r"\]\([^)]*\)", "]", markdown).split())


def links_lost(html: str, markdown: str, base: str) -> tuple[int, int]:
    """(lost, kept_text): of the page's links whose anchor text made it into the
    Markdown, how many lost their target on the way.

    Only links with a real target and an anchor text of ANCHOR_MIN_CHARS or more
    count. A link whose text is gone was dropped as boilerplate, which is fine;
    one whose text stayed but whose target did not is a lost link.
    """
    targets = set(link_targets(markdown))
    flat = _flat(markdown)
    lost = kept = 0
    for href, raw_text in anchors(html):
        text = " ".join(raw_text.split())
        if len(text) < ANCHOR_MIN_CHARS or not href or href.startswith(("#", "javascript:")):
            continue
        if text in flat:
            kept += 1
            if urljoin(base, href.strip()) not in targets:
                lost += 1
    return lost, kept


def lost_too_many(lost: int, kept: int) -> bool:
    return lost >= LOST_MIN and lost >= LOST_SHARE * kept


def html_to_markdown(
    html: str, url: str, main: MainContent | None, converter: Converter | None
) -> Converted:
    """(title, Markdown) for one page.

    Without a converter the selected HTML stays as it is (HTML is valid Markdown);
    without a main-content engine the whole page is converted with the converter's
    own boilerplate removal.
    """
    title = page_title(html)
    base = base_url(html, url)

    def whole_page() -> Converted:
        assert converter is not None
        md = absolute_links(converter.convert_page(html, base), base)
        return Converted(title, md, True, tuple(generic_blocks(html, base)))

    if converter is None:
        selected = main.select(html, url) if main is not None else html
        return Converted(title, absolute_links(selected, base), False, _blocks(selected, base))
    if main is None:
        return whole_page()
    selected = flatten_pre(main.select(html, url))
    md = absolute_links(converter.convert(selected, base), base)
    if lost_too_many(*links_lost(html, md, base)):
        return whole_page()
    return Converted(title, md, False, _blocks(selected, base))


def _blocks(html: str, base: str) -> tuple[Block, ...]:
    return tuple(generic_blocks(html, base))
