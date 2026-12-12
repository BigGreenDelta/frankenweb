"""A small HTML-fragment to Markdown writer for route data.

Routes get HTML fragments inside JSON (Thingiverse descriptions, an AliExpress
seller's description file). The page converter (S2.4) works on whole pages; these
fragments need only paragraphs, headings, lists, links, emphasis and images, so the
routes carry this one. Standard library only.
"""

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

_BLOCK = {"p", "div", "section", "article", "header", "footer", "table", "tr", "center"}
_SKIP = {"script", "style", "noscript", "template", "head"}
_SPACES = re.compile(r"[ \t\r\f\v]+")


class _Writer(HTMLParser):
    def __init__(self, base: str, images: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.images = images
        self.out: list[str] = []
        self.skip = 0
        self.pre = 0
        self.lists: list[list[int]] = []  # per open list: [ordered, counter]
        self.links: list[str | None] = []
        self.quote = 0
        self.marks: list[int] = []  # out index of each open emphasis mark

    def _newlines(self, n: int) -> None:
        text = "".join(self.out)
        have = len(text) - len(text.rstrip("\n"))
        if text.strip() and have < n:
            self.out.append("\n" * (n - have))

    def _prefix(self) -> str:
        return "> " * self.quote

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag in _SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in _BLOCK:
            self._newlines(2)
        elif re.fullmatch(r"h[1-6]", tag):
            self._newlines(2)
            self.out.append(self._prefix() + "#" * int(tag[1]) + " ")
        elif tag == "br":
            self.out.append("\n" + self._prefix())
        elif tag in ("ul", "ol"):
            self._newlines(1 if self.lists else 2)
            self.lists.append([tag == "ol", 0])
        elif tag == "li":
            self._newlines(1)
            depth = max(0, len(self.lists) - 1)
            mark = "-"
            if self.lists and self.lists[-1][0]:
                self.lists[-1][1] += 1
                mark = f"{self.lists[-1][1]}."
            self.out.append(self._prefix() + "  " * depth + mark + " ")
        elif tag in ("strong", "b", "em", "i"):
            self.marks.append(len(self.out))
            self.out.append("**" if tag in ("strong", "b") else "*")
        elif tag == "blockquote":
            self._newlines(2)
            self.quote += 1
        elif tag == "pre":
            self._newlines(2)
            self.out.append("```\n")
            self.pre += 1
        elif tag == "code" and not self.pre:
            self.out.append("`")
        elif tag == "a":
            href = a.get("href", "").strip()
            if href and not href.lower().startswith(("javascript:", "data:")):
                self.links.append(urljoin(self.base, href) if self.base else href)
                self.out.append("[")
            else:
                self.links.append(None)
        elif tag == "img" and self.images:
            src = a.get("src", "").strip()
            if src and not src.startswith("data:"):
                if src.startswith("//"):
                    src = "https:" + src
                elif self.base:
                    src = urljoin(self.base, src)
                self._newlines(2)
                self.out.append(f"![{a.get('alt', '').strip()}]({src})")
                self._newlines(2)
        elif tag in ("td", "th"):
            self.out.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in _BLOCK or re.fullmatch(r"h[1-6]", tag):
            self._newlines(2)
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            self._newlines(1 if self.lists else 2)
        elif tag in ("strong", "b", "em", "i") and self.marks:
            at = self.marks.pop()
            if not "".join(self.out[at + 1 :]).strip():
                del self.out[at]  # empty emphasis: drop the mark
            else:
                self.out.append("**" if tag in ("strong", "b") else "*")
        elif tag == "blockquote":
            self.quote = max(0, self.quote - 1)
            self._newlines(2)
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self._newlines(1)
            self.out.append("```")
            self._newlines(2)
        elif tag == "code" and not self.pre:
            self.out.append("`")
        elif tag == "a" and self.links:
            href = self.links.pop()
            if href is not None:
                self.out.append(f"]({href})")

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.pre:
            self.out.append(data)
            return
        text = _SPACES.sub(" ", data.replace("\n", " "))
        line_start = not self.out or self.out[-1].endswith("\n")
        if self.quote and line_start and text.strip():
            text = self._prefix() + text.lstrip()  # each quoted line starts with "> "
        if text.strip() or (self.out and not self.out[-1].endswith((" ", "\n"))):
            self.out.append(text)


def to_markdown(html: str | None, base: str = "", images: bool = False) -> str:
    """Markdown for an HTML fragment. base makes relative links absolute; images=True
    keeps each <img> as its own ![](src) line."""
    if not html:
        return ""
    w = _Writer(base, images)
    w.feed(html)
    w.close()
    lines = [line.rstrip() for line in "".join(w.out).splitlines()]
    text = "\n".join(lines)
    text = re.sub(r"(?<!!)\[\s*\]\([^)]*\)", "", text)  # links with no text, not images
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def inline(html: str | None, base: str = "") -> str:
    """One line of text for a short fragment (a table cell, a setting)."""
    return " ".join(to_markdown(html, base).split())
