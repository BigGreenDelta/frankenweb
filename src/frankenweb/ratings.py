"""Editorial scores and customer averages from schema.org JSON-LD."""

import re
from dataclasses import dataclass
from typing import Any

from .envelope.tokens import utf8
from .envelope.urls import resolve
from .jsonld import schema_type

_NUMBER = re.compile(r"\d{1,6}(?:\.\d{1,6})?")
_COUNT = re.compile(r"\d{1,12}|\d{1,3}(?:,\d{3}){1,3}")
_LIST = re.compile(r"^(?:the )?best\b|\b(?:vs|versus|top|roundup|comparison|list)\b", re.I)


@dataclass(frozen=True)
class Rating:
    value: float
    scale: float
    count: int | None = None
    by: str = ""

    def shown(self) -> str:
        return f"{self.value:g} out of {self.scale:g}"


@dataclass(frozen=True)
class Ratings:
    review: Rating | None = None
    customers: Rating | None = None

    def markdown(self) -> str:
        lines = []
        if review := self.review:
            lines.append(f"**Review score:** {review.shown()}, by {review.by}")
        if rating := self.customers:
            who = "customer ratings" if rating.count is None else f"{rating.count} customer ratings"
            lines.append(f"**Rating:** {rating.shown()}, the average of {who}")
        return "\n\n".join(lines)


def _only(value: object) -> dict[str, Any]:
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value if isinstance(value, dict) else {}


def _number(value: object) -> float | None:
    text = str(value).strip()
    return float(text) if _NUMBER.fullmatch(text) else None


def read_rating(node: object, *, by: str = "") -> Rating | None:
    """Schema.org defaults bestRating to 5 only when it is absent."""
    data = _only(node)
    value = _number(data.get("ratingValue"))
    scale = _number(data.get("bestRating", 5))
    if not value or not scale or value > scale:
        return None
    counts = [
        int(text.replace(",", ""))
        for key in ("ratingCount", "reviewCount")
        if _COUNT.fullmatch(text := str(data.get(key)).strip())
    ]
    if counts and not any(counts):
        return None
    return Rating(value, scale, next(filter(None, counts), None), by)


def review_score(
    nodes: list[dict[str, Any]], base: str, heading: str, *, article: bool
) -> Rating | None:
    """Require one published review of the subject named in the article heading."""
    if not heading or _LIST.search(heading):
        return None
    candidates = []
    for record in nodes:
        for node in (record, _only(record.get("mainEntity"))):
            kinds = schema_type(node)
            items = node.get("itemListElement")
            if "ItemList" in kinds and isinstance(items, list) and items:
                if all(schema_type(_only(item)) == {"SiteNavigationElement"} for item in items):
                    kinds.discard("ItemList")
            if "ItemList" in kinds or "offers" in node or "aggregateRating" in node:
                return None
            if kinds & {"Article", "NewsArticle", "BlogPosting"}:
                article = True
            if kinds & {"Product", "Review"} or "review" in node:
                candidates.append(node)
    if not article or len(candidates) != 1:
        return None
    node = candidates[0]
    if "Product" in schema_type(node):
        product, review = node, _only(node.get("review"))
        if "itemReviewed" in review:
            return None
    else:
        product, review = _only(node.get("itemReviewed")), node
        if "review" in product:
            return None
    if "Product" not in schema_type(product) or "Review" not in schema_type(review):
        return None
    if "review" in review:
        return None
    for item in (product, review):
        if "offers" in item or "aggregateRating" in item:
            return None
        if isinstance(url := item.get("url"), str) and resolve(base, url) != base:
            return None
    name = product.get("name")
    title = heading.casefold().partition(":")[0].removesuffix(" review")
    titles = (heading.casefold(), title, title + " review")
    own_headline = product.get("url") == base and review.get("headline") == heading
    if not isinstance(name, str) or (name.casefold() not in titles and not own_headline):
        return None
    publisher = _only(review.get("publisher"))
    by = publisher.get("name")
    if "Organization" not in schema_type(publisher) or not isinstance(by, str) or not by.strip():
        return None
    score = _only(review.get("reviewRating"))
    if schema_type(score) != {"Rating"} or "ratingCount" in score or "reviewCount" in score:
        return None
    return read_rating(score, by=" ".join(utf8(by).split())[:120])
