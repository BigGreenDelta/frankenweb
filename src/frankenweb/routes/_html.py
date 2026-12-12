"""A small HTML-fragment to Markdown writer for route data.

Routes get HTML fragments inside JSON (Thingiverse descriptions, an AliExpress
seller's description file). The page converter (S2.4) works on whole pages; these
fragments need only paragraphs, headings, lists, links, emphasis and images, so the
routes carry this one. Standard library only.
"""

import re
from collections.abc import Callable
from html.parser import HTMLParser
from urllib.parse import urljoin

_BLOCK = {"p", "div", "section", "article", "header", "footer", "table", "tr", "center"}
_SKIP = {"script", "style", "noscript", "template", "head"}
_SPACES = re.compile(r"[ \t\r\f\v]+")
_BLANKS = re.compile(r"\n{3,}")


# A prefix is repeated for every line. Keep its expansion independent of input depth.
_MAX_INDENT = 16
_HEADING = {f"h{i}" for i in range(1, 7)}

# Each image line gets this text after it (the AliExpress route puts OCR text there).
type AfterImage = Callable[[str], str]


class _Writer(HTMLParser):
    """Linear in the input: no step looks back over what was written. The trailing
    newlines and a count of visible characters are kept as the text is written, so
    an empty emphasis or an empty link is found without re-reading the output."""

    def __init__(self, base: str, images: bool, after_image: AfterImage | None) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.images = images
        self.after_image = after_image
        self.out: list[str] = []
        self.skip = 0
        self.pre = 0
        self.lists: list[list[int]] = []  # per open list: [ordered, counter]
        # per open link: (href or None, out index of "[", visible count at open)
        self.links: list[tuple[str | None, int, int]] = []
        self.quote = 0
        self.marks: list[tuple[int, int]] = []  # per open emphasis: (out index, count)
        self.trailing = 0  # newlines at the end of the output
        self.visible = 0  # characters written that are not whitespace
        self.srcs: list[str] = []  # every image src, in page order

    def _emit(self, text: str) -> None:
        if not text:
            return
        self.out.append(text)
        body = text.rstrip("\n")
        if body:
            self.trailing = len(text) - len(body)
            self.visible += len(body) - body.count(" ") - body.count("\t")
        else:
            self.trailing += len(text)

    def _newlines(self, n: int) -> None:
        if self.visible and self.trailing < n:
            self._emit("\n" * (n - self.trailing))

    def _prefix(self) -> str:
        return "> " * min(self.quote, _MAX_INDENT)

    def _src(self, src: str) -> str:
        if src.startswith("//"):
            return "https:" + src
        return urljoin(self.base, src) if self.base else src

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag in _SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in _BLOCK:
            self._newlines(2)
        elif tag in _HEADING:
            self._newlines(2)
            self._emit(self._prefix() + "#" * int(tag[1]) + " ")
        elif tag == "br":
            self._emit("\n" + self._prefix())
        elif tag in ("ul", "ol"):
            self._newlines(1 if self.lists else 2)
            self.lists.append([tag == "ol", 0])
        elif tag == "li":
            self._newlines(1)
            depth = min(_MAX_INDENT, max(0, len(self.lists) - 1))
            mark = "-"
            if self.lists and self.lists[-1][0]:
                self.lists[-1][1] += 1
                mark = f"{self.lists[-1][1]}."
            self._emit(self._prefix() + "  " * depth + mark + " ")
        elif tag in ("strong", "b", "em", "i"):
            self.marks.append((len(self.out), self.visible))
            self._emit("**" if tag in ("strong", "b") else "*")
        elif tag == "blockquote":
            self._newlines(2)
            self.quote += 1
        elif tag == "pre":
            self._newlines(2)
            self._emit("```\n")
            self.pre += 1
        elif tag == "code" and not self.pre:
            self._emit("`")
        elif tag == "a":
            href = a.get("href", "").strip()
            if href and not href.lower().startswith(("javascript:", "data:")):
                self.links.append((self._src(href), len(self.out), self.visible))
                self._emit("[")
            else:
                self.links.append((None, -1, 0))
        elif tag == "img":
            src = a.get("src", "").strip()
            if not src or src.startswith("data:"):
                return
            src = self._src(src)
            self.srcs.append(src)
            if self.images:
                self._newlines(2)
                self._emit(f"![{a.get('alt', '').strip()}]({src})")
                self._newlines(2)
                if self.after_image is not None:
                    self._emit(self.after_image(src))
        elif tag in ("td", "th"):
            self._emit(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in _BLOCK or tag in _HEADING:
            self._newlines(2)
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            self._newlines(1 if self.lists else 2)
        elif tag in ("strong", "b", "em", "i") and self.marks:
            at, seen = self.marks.pop()
            # the mark itself counted as visible: nothing else since means empty
            if self.visible - seen <= len(self.out[at]):
                self.visible -= len(self.out[at])
                self.out[at] = ""  # empty emphasis: drop the mark
            else:
                self._emit("**" if tag in ("strong", "b") else "*")
        elif tag == "blockquote":
            self.quote = max(0, self.quote - 1)
            self._newlines(2)
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self._newlines(1)
            self._emit("```")
            self._newlines(2)
        elif tag == "code" and not self.pre:
            self._emit("`")
        elif tag == "a" and self.links:
            href, at, seen = self.links.pop()
            if href is None:
                return
            if self.visible - seen <= 1:  # only the "[": a link with no text
                self.visible -= 1
                self.out[at] = ""
            else:
                self._emit(f"]({href})")

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.pre:
            self._emit(data)
            return
        text = _SPACES.sub(" ", data.replace("\n", " "))
        line_start = not self.out or self.out[-1].endswith("\n")
        if self.quote and line_start and text.strip():
            text = self._prefix() + text.lstrip()  # each quoted line starts with "> "
        if text.strip() or (self.out and not self.out[-1].endswith((" ", "\n"))):
            self._emit(text)


def _write(html: str, base: str, images: bool, after_image: AfterImage | None) -> _Writer:
    w = _Writer(base, images, after_image)
    w.feed(html)
    w.close()
    return w


def to_markdown(
    html: str | None, base: str = "", images: bool = False, after_image: AfterImage | None = None
) -> str:
    """Markdown for an HTML fragment. base makes relative links absolute; images=True
    keeps each <img> as its own ![](src) line, followed by after_image(src) when given.
    Linear in the input."""
    if not html:
        return ""
    w = _write(html, base, images, after_image)
    lines = [line.rstrip() for line in "".join(w.out).splitlines()]
    return _BLANKS.sub("\n\n", "\n".join(lines)).strip()


def image_sources(html: str | None, base: str = "") -> list[str]:
    """Every <img> src (made absolute, //host given https), in page order, no repeats."""
    if not html:
        return []
    return list(dict.fromkeys(_write(html, base, False, None).srcs))


def inline(html: str | None, base: str = "") -> str:
    """One line of text for a short fragment (a table cell, a setting)."""
    return " ".join(to_markdown(html, base).split())
