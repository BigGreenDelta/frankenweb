"""Product scores from schema.org records, in page order."""

import re
from dataclasses import dataclass
from typing import Any

from .envelope.tokens import utf8
from .jsonld import schema_type

_NUMBER = re.compile(r"\d{1,6}(?:\.\d{1,20})?")
_COUNT = re.compile(r"\d{1,12}|\d{1,3}(?:,\d{3}){1,3}")


@dataclass(frozen=True)
class Rating:
    value: float
    scale: float
    count: int | None
    by: str
    source: str

    def line(self, name: str, average: bool) -> str:
        title = "Rating" if average else "Review score"
        subject = f"{name or 'unnamed item'}, "
        score = f"{str(self.value).removesuffix('.0')} out of {str(self.scale).removesuffix('.0')}"
        credit = f", by {self.by}" if self.by else ""
        if average:
            count = f"{self.count} " if self.count is not None else ""
            credit = f", the average of {count}customer ratings"
        return f"**{title}:** {subject}{score}{credit}"


@dataclass(frozen=True)
class Ratings:
    review: Rating | None = None
    customers: Rating | None = None
    markdown: str = ""


def _name(value: object) -> str:
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if isinstance(value, dict):
        value = value.get("name")
    return " ".join(utf8(value).split()) if isinstance(value, str) else ""


def _number(value: object) -> float | None:
    if not isinstance(value, str | int | float):
        return None
    text = str(value).strip()
    return float(text) if _NUMBER.fullmatch(text) else None


def _rating(data: dict[str, Any], by: str, source: str) -> Rating | None:
    value = _number(data.get("ratingValue"))
    scale = _number(data.get("bestRating") or 5)
    if value is None or not scale or value > scale:
        return None
    counts = [
        int(text.replace(",", ""))
        for key in ("ratingCount", "reviewCount")
        if isinstance(raw := data.get(key), str | int)
        and _COUNT.fullmatch(text := str(raw).strip())
    ]
    return Rating(value, scale, next(filter(None, counts), 0 if counts else None), by, source)


def read_ratings(nodes: list[dict[str, Any]], microdata: list[dict[str, Any]]) -> Ratings:
    """Carry the subject and publisher down to each score, including inside lists."""
    lines: list[str] = []
    reviews: list[Rating] = []
    averages: list[Rating] = []
    products: set[str] = set()
    ids = {node["@id"]: node for node in nodes if isinstance(node.get("@id"), str)}

    def full(node: dict[str, Any]) -> dict[str, Any]:
        return {**ids.get(str(node.get("@id")), {}), **node}

    for records, source in ((nodes, "json-ld"), (microdata, "microdata")):
        stack: list[tuple[Any, str, Any, str]] = [(records, "", None, "")]
        while stack:
            node, key, subject, by = stack.pop()
            if isinstance(node, list):
                stack.extend((item, key, subject, by) for item in reversed(node))
                continue
            if not isinstance(node, dict):
                continue
            kinds = schema_type(node)
            if "Product" in kinds:
                products.add(_name(full(node)) or f"#{len(products)}")
                subject = node
            elif (
                "aggregateRating" in node
                or "review" in node
                or (subject is None and "reviewRating" in node)
            ):
                subject = node
            subject = node.get("itemReviewed", subject)
            if isinstance(subject, list) and len(subject) == 1:
                subject = subject[0]
            if isinstance(subject, dict):
                subject = full(subject)
            by = _name(node.get("publisher")) or _name(node.get("author")) or by
            if "ratingValue" in node:
                average = key == "aggregateRating" or "AggregateRating" in kinds
                field = "aggregateRating" if average else "review.reviewRating"
                if score := _rating(node, by, f"{source}:{field}"):
                    line = score.line(_name(subject), average)
                    if average and line in lines:
                        continue
                    lines.append(line)
                    if isinstance(subject, dict) and "Product" in schema_type(subject):
                        (averages if average else reviews).append(score)
            stack.extend(
                (item, prop, subject, by)
                for prop, item in reversed(node.items())
                if isinstance(item, dict | list)
            )
    return Ratings(
        reviews[0] if len(products) == 1 and len(reviews) == 1 else None,
        averages[0] if len(products) == 1 and len(averages) == 1 else None,
        "\n\n".join(lines),
    )
