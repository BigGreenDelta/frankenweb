"""Pure helpers for the Obscura spike: text reduction, page checks and table output.

No network and no browser here, so tests/spikes/ can run these in CI.
"""

import hashlib
import re
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

# Tags whose content is not body text. <title> is left out on purpose: an app
# shell that never rendered often still has the product name in its title, and
# must_contain must not pass on that. page_title() reads it separately.
_SKIP = frozenset({"script", "style", "noscript", "template", "svg", "title"})
# Tags that end a line of text.
_BLOCK = frozenset(
    {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "td",
        "th",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "section",
        "article",
        "header",
        "footer",
        "ul",
        "ol",
        "table",
        "pre",
        "blockquote",
    }
)


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self.skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def html_text(html: str) -> str:
    """Body text of an HTML document, one line per block, spaces collapsed.

    Both engines' page.content() goes through this same reducer, so text
    lengths compare fairly; innerText would depend on each engine's layout.
    """
    parser = _TextParser()
    parser.feed(html)
    parser.close()
    lines = (re.sub(r"\s+", " ", line).strip() for line in "".join(parser.parts).split("\n"))
    return "\n".join(line for line in lines if line)


def page_title(html: str) -> str:
    """The document title, spaces collapsed, or "" when there is none."""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if not m:
        return ""
    parser = _TextParser()
    parser.feed(m.group(1))
    parser.close()
    return re.sub(r"\s+", " ", "".join(parser.parts)).strip()


def quote_count(html: str) -> int:
    """Quotes on a quotes.toscrape.com page (the corpus quote-count check)."""
    return len(re.findall(r'class="quote"', html))


def missing(text: str, needles: list[str]) -> list[str]:
    """The must_contain strings not found in text."""
    return [n for n in needles if n not in text]


# Markers of a page that is not the content we asked for. Lowercase.
_SOFT_BLOCK = {
    "amazon-captcha": ("enter the characters you see below", "/errors/validatecaptcha"),
    "amazon-dogs": ("sorry! something went wrong", "dogsofamazon"),
    # Only challenge pages. Cloudflare also injects a challenge-platform script into
    # pages it let through, so that string alone is no block.
    "cloudflare": ("cf-chl-", "just a moment..."),
    "pow-challenge": ("challengeid", "cookies must be enabled"),
}


def soft_block(html: str) -> str | None:
    """Name of the first block marker found in html, or None."""
    low = html.lower()
    for name, marks in _SOFT_BLOCK.items():
        if any(m in low for m in marks):
            return name
    return None


def amazon_variant_rows(html: str) -> int:
    """Variant rows Amazon put into the page, counted from its twister data.

    A product with variants ships a dimension-value map keyed by ASIN. Zero
    means the variant data is not in this HTML.
    """
    m = re.search(r'"dimensionValuesDisplayData"\s*:\s*\{(.*?)\}', html, re.S)
    if m:
        return len(re.findall(r'"[A-Z0-9]{10}"\s*:', m.group(1)))
    return len(set(re.findall(r'data-asin="([A-Z0-9]{10})"[^>]*data-dp-url', html)))


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def png_info(data: bytes) -> tuple[int, int, float]:
    """(width, height, share of pure-ish red pixels) of an 8-bit RGB or RGBA PNG.

    The probe page has a red box on white, so the red share tells a real
    rendering from a blank or placeholder image.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat = 8, b""
    width = height = depth = ctype = 0
    while pos < len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            width, height = int.from_bytes(body[:4], "big"), int.from_bytes(body[4:8], "big")
            depth, ctype = body[8], body[9]
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    if depth != 8 or ctype not in (2, 6):
        raise ValueError(f"unsupported PNG depth={depth} colour type={ctype}")
    bpp = 3 if ctype == 2 else 4
    raw = zlib.decompress(idat)
    stride = width * bpp
    prev = bytearray(stride)
    red = 0
    for y in range(height):
        start = y * (stride + 1)
        ftype, line = raw[start], bytearray(raw[start + 1 : start + 1 + stride])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ftype == 1:
                line[i] = (line[i] + a) & 0xFF
            elif ftype == 2:
                line[i] = (line[i] + b) & 0xFF
            elif ftype == 3:
                line[i] = (line[i] + (a + b) // 2) & 0xFF
            elif ftype == 4:
                line[i] = (line[i] + _paeth(a, b, c)) & 0xFF
        for x in range(0, stride, bpp):
            if line[x] > 180 and line[x + 1] < 60 and line[x + 2] < 60:
                red += 1
        prev = line
    return width, height, red / max(1, width * height)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sums_entry(sums_text: str, asset: str) -> str | None:
    """The sha256 that a SHA256SUMS file lists for asset, or None."""
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset:
            return parts[0].lower()
    return None


def markdown_table(header: list[str], rows: list[list[Any]]) -> str:
    """A GitHub Markdown table. Pipes inside cells are escaped."""

    def cell(v: Any) -> str:
        return str(v).replace("|", "\\|").replace("\n", " ")

    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return "\n".join(out)
