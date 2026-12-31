"""Read the regions the page declares, keeping their HTML for the converter."""

import re

from lxml import etree
from lxml.html import HtmlElement, HTMLParser, document_fromstring

from .. import __version__
from .base import EngineContext, Health

_HIDDEN = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!\s*important\s*)?(?:;|$)",
    re.I,
)
_NAV = "nav,[role=navigation],[role=menu],[role=menubar]"
_CONTENT = "main,[role=main],article,[role=article],section,aside,[role=region],[role=tabpanel]"
_FIELDS = {"a", "span", "time", "small", "cite", "s", "del", "ins", "b", "strong", "label"}


def unavailable(node: HtmlElement) -> bool:
    return (
        "hidden" in node.attrib
        or "inert" in node.attrib
        or node.get("aria-hidden", "").lower() == "true"
        or bool(_HIDDEN.search(node.get("style", "")))
    )


def _menu_key(node: HtmlElement) -> tuple[tuple[str, ...], str]:
    return tuple(node.xpath(".//a/@href")), " ".join(node.text_content().split())


def _remove_chrome(root: HtmlElement) -> None:
    # A mobile list can be a second copy of a declared navigation list.
    navigation = root.cssselect(_NAV)
    if menus := root.cssselect("ul.mobile-menu"):
        copies = {_menu_key(nav) for nav in navigation}
        for menu in menus:
            if menu.find(".//a[@href]") is not None and _menu_key(menu) in copies:
                menu.drop_tree()
    for node in navigation + root.cssselect(
        "script,style,template,[role=banner],[role=contentinfo]"
    ):
        if node.getparent() is not None:
            node.drop_tree()
    content = set(root.cssselect(_CONTENT))
    for node in root.cssselect("header,footer,[hidden],[inert],[aria-hidden],[style]"):
        # A tab panel is explicitly alternate content, even when another tab is active.
        if node.get("role") == "tabpanel":
            node.attrib.pop("hidden", None)
        outer = node.tag in {"header", "footer"} and content.isdisjoint(node.iterancestors())
        if (outer or unavailable(node)) and node.getparent() is not None:
            node.drop_tree()


def landmarks(root: HtmlElement) -> list[HtmlElement]:
    return root.cssselect("main,[role=main]") or root.cssselect("article,[role=article]")


def _regions(root: HtmlElement) -> list[HtmlElement]:
    primary = landmarks(root)
    if len(primary) != 1:
        return [root]
    # Keep separate sections (including discussion), labelled panels and the
    # primary region once each. A wrapper around main must not pull the page back in.
    main = primary[0]
    wrappers = set(main.iterancestors())
    regions = {main}
    for part in root.cssselect(
        "section,article,[role=article],[role=region],[role=tabpanel],dialog,[role=dialog],"
        "aside[aria-label],[aria-labelledby],p"
    ):
        if part not in wrappers and regions.isdisjoint(part.iterancestors()):
            regions.add(part)
    return [node for node in root.iter() if node in regions]


def _format(root: HtmlElement) -> None:
    # The converter drops forms wholesale, including product variant names.
    for form in root.iter("form"):
        form.tag = "div"
        for submit in form.cssselect("button[type=submit]"):
            submit.drop_tree()
    for code in root.xpath(".//code[not(ancestor::pre)]"):
        if code.find(".//pre") is not None:
            code.drop_tag()
        elif code.find(".//br") is not None or "\n" in code.text_content().strip():
            code.tag = "pre"
    # Syntax highlighting often splits a word over several spans. Never
    # separate them inside code or preformatted text.
    for node in root.iter(*_FIELDS):
        after = node.getnext()
        if next(node.iterancestors("pre", "code"), None) is not None:
            continue
        if not node.tail and after is not None and after.tag in _FIELDS:
            node.tail = " "
        elif (
            node.tail
            and not node.tail[0].isspace()
            and (
                node.tag == "label"
                or "visually-hidden" in node.classes
                or (node.text or "").endswith(":")
            )
        ):
            node.tail = " " + node.tail


class MainContent:
    caps = frozenset({"main_content"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def health(self) -> Health:
        return Health("hello" in self.select("<main>hello</main>", ""))

    def select(self, html: str, url: str) -> str:
        try:
            # The fetcher has already decoded the page, including any XML prolog.
            root = document_fromstring(html.encode(), parser=HTMLParser(encoding="utf-8"))
        except etree.ParserError, ValueError:
            return ""
        if unavailable(root):
            return ""
        _remove_chrome(root)
        body = root.find("body")
        if body is None or (not len(body) and not (body.text or "").strip()):
            return ""
        result = []
        for region in _regions(body):
            _format(region)
            result.append(
                etree.tostring(region, encoding="unicode", method="html", with_tail=False)
            )
        return "\n".join(result)


DEFAULT = MainContent(EngineContext("reader", __version__))
