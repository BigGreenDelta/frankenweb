"""The scores a page states for the one product it is about, from its JSON-LD.

Two different things, never mixed: the score of the reviewer who wrote the page
(a magazine), and the average of the ratings that customers gave (a shop).
"""

import json
import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from lxml.html import HtmlElement

from .envelope.tokens import utf8
from .envelope.urls import resolve

_NUMBER = re.compile(r"\d{1,6}(?:\.\d{1,6})?")
_COUNT = re.compile(r"\d{1,12}|\d{1,3}(?:,\d{3}){1,3}")
_OUT_OF = re.compile(
    r"(?<![\d.,/])(\d{1,3}(?:\.\d{1,2})?)\s*(?:/|out of)\s*(\d{1,3})(?![\d.,/]*\d)"
)
_OWN_SCORE = re.compile(r"(?:our|overall|review|editor'?s) (?:rating|score)", re.I)
_REVIEW_WORDS = {"review", "reviewed"}
_MAX_NODES = 64
_MAX_NAME = 120


@dataclass(frozen=True)
class Rating:
    value: float
    scale: float | None = None  # the best possible value; None: the page does not state it
    count: int | None = None  # how many customers rated
    by: str = ""  # the reviewer


@dataclass(frozen=True)
class Ratings:
    review: Rating | None = None
    customers: Rating | None = None

    def markdown(self) -> str:
        """Lines for the top of the page text; "" without a score."""
        lines = []
        if review := self.review:
            lines.append(f"**Review score:** {_shown(review)}, by {review.by}")
        if rating := self.customers:
            who = "customer ratings" if rating.count is None else f"{rating.count} customer ratings"
            lines.append(f"**Rating:** {_shown(rating)}, the average of {who}")
        return "\n\n".join(lines)


def _shown(rating: Rating) -> str:
    if rating.scale is None:
        return f"{rating.value:g} (the page does not state the scale)"
    return f"{rating.value:g} out of {rating.scale:g}"


def _text(value: object) -> str:
    return " ".join(utf8(value).split())[:_MAX_NAME] if isinstance(value, str) else ""


def _number(value: object) -> float | None:
    text = str(value).strip()
    return float(text) if _NUMBER.fullmatch(text) else None


def _only(value: object) -> dict[str, Any]:
    """The one JSON object in value, or {}: several have no single answer."""
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value if isinstance(value, dict) else {}


def _types(node: dict[str, Any]) -> set[str]:
    kinds = node.get("@type")
    return {
        kind.rsplit("/", 1)[-1]
        for kind in (kinds if isinstance(kinds, list) else [kinds])
        if isinstance(kind, str)
    }


def read(node: object, *, by: str = "") -> Rating | None:
    """A schema.org Rating or AggregateRating. None for a value that cannot be right.
    A scale the node does not give stays unknown, although many pages mean 5."""
    data = _only(node)
    value, scale = _number(data.get("ratingValue")), _number(data.get("bestRating"))
    if not value or (scale is not None and value > scale):
        return None
    counts = [
        int(text.replace(",", ""))
        for key in ("ratingCount", "reviewCount")
        if _COUNT.fullmatch(text := str(data.get(key)).strip())
    ]
    if counts and not any(counts):
        return None  # an average of no ratings
    return Rating(value, scale, next(filter(None, counts), None), by)


def _nodes(tree: HtmlElement) -> Iterator[dict[str, Any]]:
    """The top records of the page's JSON-LD, without the entries of its lists."""
    for script in tree.xpath("//script[@type='application/ld+json']")[:_MAX_NODES]:
        try:
            data = json.loads(script.text or "")
        except ValueError, RecursionError:
            continue
        for record in (data if isinstance(data, list) else [data])[:_MAX_NODES]:
            if not isinstance(record, dict):
                continue
            graph = record.get("@graph")
            for node in (graph if isinstance(graph, list) else [record])[:_MAX_NODES]:
                if isinstance(node, dict):
                    yield node
                    if isinstance(entity := node.get("mainEntity"), dict):
                        yield entity


def _subject(name: object) -> list[str]:
    text = unicodedata.normalize("NFKC", _text(name)).casefold()
    return re.findall(r"\w+(?:\.\d+)?", re.sub(r"(?<=\w)['\u2019](?=\w)", "", text))


def _same_product(name: object, heading: str) -> bool:
    """ "Lamp 2" is the subject of "Lamp 2", "Lamp 2 review" and "Lamp 2 review: bright",
    not of "Lamp 2 Pro review"."""
    words, title = _subject(name), _subject(heading)
    if words and words[-1] in _REVIEW_WORDS:
        words.pop()
    rest = title[len(words) :]
    return bool(words) and (
        title == _subject(name)
        or (title[: len(words)] == words and (not rest or rest[0] in _REVIEW_WORDS))
    )


def _address(url: str) -> tuple[str, str, str]:
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    return host, parts.path.rstrip("/"), parts.query


def _reviewer(review: dict[str, Any], product: dict[str, Any], article: bool, site: str) -> str:
    """Who gave the page's own score, or "" when that may be one of the customers."""
    author = _only(review.get("author"))
    named = _text(_only(review.get("publisher")).get("name"))
    if not named and "Organization" in _types(author):
        named = _text(author.get("name"))
    sold = "offers" in product or "aggregateRating" in product
    if named:
        return named if article or not sold else ""
    return (site or _text(author.get("name"))) if article and not sold else ""


def _drawn_scale(content: HtmlElement, value: float) -> float | None:
    """5 when the box labelled "Our rating" draws five stars and fills as many as the
    score. Another number of stars could be the filled ones alone."""
    for label in content.xpath(
        ".//*[not(*)][string-length(normalize-space()) > 8][string-length(normalize-space()) < 32]"
    ):
        text = " ".join(label.text_content().split())
        box = label.getparent()
        if not _OWN_SCORE.fullmatch(text.rstrip(":")) or box is None:
            continue
        stars = [
            (star.get("class"), *(part.get("class") for part in star))
            for star in box.xpath(".//svg | .//i[contains(@class, 'star')]")
        ]
        if len(stars) != 5 or " ".join(box.text_content().split()) != text:
            continue
        if next((i for i, star in enumerate(stars) if star != stars[0]), 5) == int(value):
            return 5.0
    return None


def _stated_scale(content: HtmlElement, value: float) -> float | None:
    """The scale the page shows beside the same value, as in "4.4 out of 5 stars"."""
    scales = {
        float(scale)
        for text in content.xpath(".//@aria-label | .//@title | .//text()[not(parent::script)]")
        if len(text) < 300
        for shown, scale in _OUT_OF.findall(text)
        if float(shown) == value
    }
    scale = scales.pop() if len(scales) == 1 else None
    return scale if scale and scale >= value else None


def _with_scale(
    rating: Rating | None, content: HtmlElement, *readers: Callable[..., float | None]
) -> Rating | None:
    if rating is None or rating.scale is not None:
        return rating
    scale = next((found for find in readers if (found := find(content, rating.value))), None)
    return Rating(rating.value, scale, rating.count, rating.by)


def page_ratings(
    tree: HtmlElement,
    content: HtmlElement,
    base: str,
    headings: tuple[str, ...],
    site: str,
    product: dict[str, Any],
) -> Ratings:
    """The scores of the product the page is about. product: the shop product that the
    page is known to be about, or {}. A review counts when its address is the page's own
    or, without an address, when its name is the page's heading. A page with reviews of
    several products has no score of its own."""
    nodes = list(_nodes(tree))
    canonical = tree.xpath("//head/link[@rel='canonical']/@href")[:1]
    pages = {_address(url) for url in (base, *(resolve(base, url) for url in canonical)) if url}
    article = "article" in tree.xpath("//head/meta[@property='og:type']/@content") or any(
        kind.endswith("Article") or kind == "BlogPosting" for node in nodes for kind in _types(node)
    )
    found: dict[tuple[str, ...], Rating | None] = {}
    for node in nodes:
        kinds = _types(node)
        if "Review" in kinds:
            review, subject = node, _only(node.get("itemReviewed"))
            links = [node.get("url")]
        elif "Product" in kinds:
            review, subject = _only(node.get("review")), node
            links = [node.get("url"), review.get("url")]
        else:
            continue
        addresses = [resolve(base, link) for link in links if isinstance(link, str) and link]
        names = [subject.get("name"), review.get("name"), review.get("headline")]
        own = (
            any(_address(address) in pages for address in addresses)
            if addresses
            else any(_same_product(name, heading) for name in names for heading in headings)
        )
        if own and (by := _reviewer(review, subject, article, site)):
            if raw := _only(review.get("reviewRating")):
                name, rating = tuple(_subject(subject.get("name"))), read(raw, by=by)
                found[name] = rating if found.setdefault(name, rating) == rating else None
    score = next(iter(found.values())) if len(found) == 1 else None
    return Ratings(
        _with_scale(score, content, _drawn_scale),
        _with_scale(read(product.get("aggregateRating")), content, _stated_scale),
    )
