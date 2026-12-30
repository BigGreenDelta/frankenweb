"""An RTINGS review page as plain HTML: its scores, test results and text.

The page is a set of script-made boxes. The scores sit beside empty icons, and the
main-content step drops them. This keeps what a visitor reads, in page order, and
leaves menus, prices, adverts and sign-up boxes out. It loads nothing itself.
"""

import re
from html import escape
from typing import NamedTuple

from lxml.etree import ParserError
from lxml.html import HtmlElement, fromstring, tostring

from .. import extraction

_DROP = (
    "advertisement",
    "bookmarks_controls",
    "newsletter_section",
    "price_box",
    "product_page_prices",
    "product_page_retailers_section",
    "product_vue_page-section-filters",
    "product_vue_page-test-coverage",
    "recommendation_tags",
    "test_group-footer",
    "trust_component",
    "usage_card-usages",  # the scores once more, as a chart
)
_NO_TESTS = (
    "Incomplete page: the test results of the review are filled in by script and were not read"
)
_LOADING = "Incomplete page: a part of the review was still loading and was not read"
_FREE_LEFT = re.compile(r"\bfree reviews? left\b", re.I)


class Review(NamedTuple):
    html: str
    unread: str  # why the review is not whole, or ""
    free_left: str  # the page's own line about the free reviews left, or ""


def _classes(node: HtmlElement) -> set[str]:
    return set((node.get("class") or "").split())


def _find(node: HtmlElement, name: str) -> list[HtmlElement]:
    return node.xpath(
        ".//*[contains(concat(' ', normalize-space(@class), ' '), $name)]", name=f" {name} "
    )


def _text(node: HtmlElement, name: str = "") -> str:
    """The text of a node, or of the first node of a class inside it."""
    found = _find(node, name)[:1] if name else [node]
    return " ".join("".join(found[0].itertext()).split()) if found else ""


def _heading(level: int, name: str, score: str = "") -> str:
    return f"<h{level}>{escape(f'{name}: {score}' if score else name)}</h{level}>"


def _raw(node: HtmlElement) -> str:
    return tostring(node, encoding="unicode", with_tail=False)


def _table(columns: tuple[str, str], rows: list[tuple[str, str]]) -> str:
    if not rows:
        return ""
    head = "".join(f"<th>{escape(name)}</th>" for name in columns)
    body = "".join(f"<tr><td>{escape(a)}</td><td>{escape(b)}</td></tr>" for a, b in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _top(box: HtmlElement) -> list[str]:
    """Title, authors, dates, main facts and the score card."""
    out = [_heading(1, _text(box, "e-page_title"))]
    for name in ("author", "update", "methodology"):
        for node in _find(box, f"product_vue_page-hero-{name}"):
            lines = node.xpath("./div[normalize-space(.)]") or [node]
            out += [f"<p>{escape(_text(line))}</p>" for line in lines]
    facts = [
        f"<li>{escape(_text(item, 'featured_item-label'))}: "
        f"{escape(_text(item, 'featured_item-text'))}</li>"
        for item in _find(box, "featured_item")
    ]
    if facts:
        out.append(f"<ul>{''.join(facts)}</ul>")
    rows = _find(box, "scorecard-row")
    scores = [(_text(row, "scorecard-row-name"), _text(row, "score_box-value")) for row in rows]
    if scores:
        out.append(_heading(2, "Scores (out of 10)"))
        for (name, score), row in zip(scores, rows, strict=True):
            if "is-top" in _classes(row):
                out.append(f"<p>Main score: {escape(score)} ({escape(name)})</p>")
        out.append(_table(("Use", "Score"), scores))
    return out


def _verdict(card: HtmlElement) -> list[str]:
    out = [_heading(3, _text(card, "usage_card-summary-name"), _text(card, "score_box-value"))]
    for body in _find(card, "usage_card-summary-text"):
        out += [_raw(node) for node in body if "e-rich_content" in _classes(node)]
        for group in _find(body, "usage_card-summary-group"):
            items = "".join(f"<li>{escape(_text(item))}</li>" for item in group.iter("li"))
            name = escape(_text(group, "usage_card-summary-group-name"))
            out.append(f"<p>{name}:</p><ul>{items}</ul>")
    return out


def _test(group: HtmlElement) -> list[str]:
    name = _text(group, "t-card-title")
    header = _find(group, "test_group-header")
    out = [_heading(4, name, _text(header[0], "score_box-value") if header else "")]
    rows, notes = [], []
    for value in _find(group, "test_value"):
        # A picture, a video or a graph has no such result.
        for result in _find(value, "test_result_value")[:1]:
            label = _text(value, "test_value-label")
            if label:
                rows.append((label, _text(result)))
            else:
                notes.append(f"<div>{_raw(result)}</div>")
    out += [_table((name, "Result"), rows), *notes]
    return out + [_raw(node) for node in _find(group, "test_group-description")]


def _walk(node: HtmlElement) -> list[str]:
    if not isinstance(node.tag, str):
        return []
    names = _classes(node)
    if "usage_card-summary" in names:
        return _verdict(node)
    if "test_group" in names:
        return _test(node)
    if "e-page_section_title" in names:
        return [_heading(2, _text(node))]
    if "product_vue_page-category" in names:
        return [_heading(3, _text(node))]
    if "card_compare-header" in names:
        return [_heading(3, _text(node, "t-card-title"))]
    if "e-rich_content" in names or node.tag in {"p", "ul", "ol", "table"}:
        return [_raw(node)]
    return [part for child in node for part in _walk(child)]


def _sections(content: HtmlElement) -> list[str]:
    out = []
    for section in content:
        parts = _walk(section)
        # A title alone stands over a video, or over a box that was not filled.
        if any(not part.startswith("<h2>") for part in parts):
            out += parts
    return out


def read_review(html: str, url: str) -> Review | None:
    """The review of a filled-in RTINGS page; None for any other page."""
    if not extraction.is_rtings_review(url):
        return None
    try:
        page = fromstring(html)
    except ParserError, ValueError:
        return None
    boxes = page.xpath("//*[@data-vue='ProductVuePage']")
    if not boxes or not _text(boxes[0], "e-page_title"):
        return None
    box = boxes[0]
    for node in box.xpath(".//script | .//style | .//a[not(normalize-space(.))]"):
        node.drop_tree()
    for name in _DROP:
        for node in _find(box, name):
            node.drop_tree()
    unread = ""
    if not any(_text(node) for node in _find(box, "test_result_value")):
        unread = _NO_TESTS
    elif _find(box, "product_vue_page-loading_container"):
        unread = _LOADING
    out = _top(box)
    for content in _find(box, "product_vue_page-content"):
        out += _sections(content)
    left = [
        _text(node)
        for node in page.xpath("//*[@data-node='insider_status_text']")
        if not node.xpath(
            "ancestor-or-self::*[contains(concat(' ', normalize-space(@class), ' '), ' is-hidden ')"
            " or contains(translate(@style, ' ', ''), 'display:none')]"
        )
    ]
    head = f"<head><title>{escape(_text(box, 'e-page_title'))}</title></head>"
    return Review(
        f"<html>{head}<body><article>{''.join(out)}</article></body></html>",
        unread,
        next((line for line in left if _FREE_LEFT.search(line)), ""),
    )
