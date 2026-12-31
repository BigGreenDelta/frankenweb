"""Page evidence from one response, before the main-content selector runs."""

import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from decimal import Decimal
from typing import Any, Literal, cast
from urllib.parse import parse_qs, urlsplit

from lxml import etree
from lxml.html import HtmlElement, HTMLParser, fromstring

from . import jsonld
from .engines.base import Captured
from .envelope.types import (
    Block,
    EvidenceAlternative,
    EvidenceRecord,
    ExtractedField,
    Extraction,
    Price,
    ProductFacts,
)
from .envelope.urls import resolve
from .jsonld import schema_type
from .ratings import Ratings, read_ratings

type PageKind = Literal[
    "resource", "product", "discussion", "article", "listing", "access_barrier", "unknown"
]
type Metric = Literal["likes", "collects", "downloads", "file_count", "views", "votes", "total"]
type FieldName = (
    Literal[
        "identity",
        "files",
        "licence",
        "size",
        "variant",
        "price",
        "currency",
        "seller",
        "delivery",
        "root_post",
        "replies",
        "badges",
        "heading",
        "body",
        "byline",
        "published",
        "entries",
        "quotes",
        "next_page",
        "barrier",
        "preview",
        "rating",
    ]
    | Metric
)
type Confidence = Literal["high", "medium", "low"]
type FieldState = Literal["present", "missing", "unavailable", "conflicting"]

CLOUDFLARE_CHALLENGE_REASON = "Cloudflare blocks automated reads (managed challenge)"


@dataclass(frozen=True)
class Intent:
    """Explicit requirements extend the selected page contract."""

    kind: PageKind | None = None
    required: tuple[FieldName, ...] = ()


@dataclass(frozen=True)
class Classification:
    kind: PageKind
    confidence: Confidence
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ResourceFile:
    name: str
    href: str = ""
    file_id: str = ""


@dataclass(frozen=True)
class Entry:
    title: str
    href: str


@dataclass(frozen=True)
class Quote:
    text: str


@dataclass(frozen=True)
class ReplyRef:
    post_id: str
    parent_id: str


type Value = (
    str
    | int
    | bool
    | tuple[ResourceFile, ...]
    | tuple[Entry, ...]
    | tuple[ReplyRef, ...]
    | tuple[Quote, ...]
)


@dataclass(frozen=True)
class Observation:
    """None records explicit unavailability. Absence of observations means missing."""

    value: Value | None
    source: str


@dataclass(frozen=True)
class Evidence:
    state: FieldState
    observations: tuple[Observation, ...] = ()
    resolved: Value | None = None

    @property
    def value(self) -> Value | None:
        return (
            (self.resolved if self.resolved is not None else self.observations[0].value)
            if self.state == "present"
            else None
        )


def reconcile(observations: tuple[Observation, ...]) -> Evidence:
    """Resolve a field within one item and one capture."""
    if not observations:
        return Evidence("missing")
    files = _reconcile_files(observations)
    if files is not None:
        return Evidence("present", observations, files)
    if any(
        type(item.value) is not type(observations[0].value) or item.value != observations[0].value
        for item in observations
    ):
        return Evidence("conflicting", observations)
    return Evidence("unavailable" if observations[0].value is None else "present", observations)


def _reconcile_files(observations: tuple[Observation, ...]) -> tuple[ResourceFile, ...] | None:
    if len(observations) < 2:
        return None
    merged: dict[str, ResourceFile] = {}
    for observation in observations:
        records = observation.value
        if not isinstance(records, tuple) or not records:
            return None
        indexed = {record.name: record for record in records if isinstance(record, ResourceFile)}
        if len(indexed) != len(records):
            return None
        if not merged:
            merged = indexed
            continue
        if merged.keys() != indexed.keys():
            return None
        for name, record in indexed.items():
            previous = merged[name]
            if (previous.href and record.href and previous.href != record.href) or (
                previous.file_id and record.file_id and previous.file_id != record.file_id
            ):
                return None
            merged[name] = ResourceFile(
                name, previous.href or record.href, previous.file_id or record.file_id
            )
    return tuple(merged.values())


@dataclass(frozen=True)
class PageExtraction:
    """Evidence for the primary item in a single engine reply.

    Each instance belongs to its own capture, even when another reply has the
    same URL. Never pool observations across attempts, redirects, or sessions.
    """

    page: Classification
    required: tuple[FieldName, ...]
    optional: tuple[FieldName, ...]
    fields: dict[FieldName, Evidence]
    ready: tuple[FieldName, str] | None = None
    item: str = ""
    # The JSON-LD Product the page is about, for the reader of its price and stock.
    product: dict[str, Any] = dataclass_field(default_factory=dict, repr=False)
    ratings: Ratings = Ratings()
    # Why the text of this reply is not the whole page, whatever the caller asked for.
    unread: str = ""

    @property
    def gaps(self) -> tuple[FieldName, ...]:
        return tuple(name for name in self.required if self.fields[name].state != "present")


_CONTRACTS: dict[PageKind, tuple[tuple[FieldName, ...], tuple[FieldName, ...]]] = {
    "resource": (
        ("identity", "files"),
        ("licence", "size", "file_count", "likes", "collects", "downloads", "views"),
    ),
    "product": (("identity", "variant", "price", "currency"), ("seller", "delivery", "rating")),
    "discussion": (("root_post", "replies"), ("votes", "badges")),
    "article": (("heading", "body"), ("byline", "published")),
    "listing": (("entries",), ("total", "next_page")),
    "access_barrier": (("barrier",), ("preview",)),
    "unknown": ((), ()),
}

_METRICS: dict[str, Metric] = {
    "likes": "likes",
    "collects": "collects",
    "downloads": "downloads",
    "files": "file_count",
    "file count": "file_count",
    "views": "views",
    "votes": "votes",
    "total": "total",
}
_LABELS = "|".join(_METRICS)
_NUMBER = r"(?:[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4})"
_UNAVAILABLE = {"not available", "unavailable", "not disclosed", "hidden"}
_METRIC_LINE = re.compile(
    rf"({_LABELS})\s*:?\s+({_NUMBER}|{'|'.join(sorted(_UNAVAILABLE))})"
    rf"|({_NUMBER})\s+({_LABELS})",
    re.I,
)
_FILE_NAME = re.compile(r"\.[a-z0-9]{1,12}$", re.I)
_LOGIN = re.compile(r"\b(?:log in|login|sign in|sign-in|authentication required)\b", re.I)
_CAPTCHA_PROMPT = re.compile(r"\b(?:verify (?:that )?you are human|captcha verification)\b", re.I)
_QUOTE_SELECTOR = "blockquote, .quote .text"
_FILE_SELECTOR = "table:has(caption) td a[href], a[download], [data-file-id]"
_HIDDEN_STYLE = re.compile(r"(?:^|;)(?:display:none|visibility:hidden)(?:!important)?(?:;|$)")
_MAX_RECORDS = 64
_MAX_TEXT = 512
_MAX_STRUCTURED_BYTES = 64 * 1024


def login_redirect(url: str, destination: str) -> bool:
    """A same-origin authentication redirect carrying a return destination."""
    try:
        source = urlsplit(url)
        target = urlsplit(resolve(url, destination))
        if (target.scheme, target.netloc) != (
            source.scheme,
            source.netloc,
        ) or target.path == source.path:
            return False
        if target.path.rstrip("/").rsplit("/", 1)[-1].casefold() not in {
            "login",
            "signin",
            "sign-in",
            "log-in",
        }:
            return False
        query = parse_qs(target.query, max_num_fields=64)
        for name in ("return_to", "openid.return_to"):
            for value in query.get(name, ()):
                back = urlsplit(resolve(url, value))
                if (back.scheme, back.netloc) == (
                    source.scheme,
                    source.netloc,
                ) and back.path != target.path:
                    return True
    except ValueError:
        pass
    return False


def login_location(url: str, destination: str) -> str:
    """Report the login endpoint without the return query or any parameters."""
    return resolve(url, destination).partition("?")[0].partition("#")[0]


def access_barrier(reason: str, source: str) -> PageExtraction:
    return assess(
        Classification("access_barrier", "high", (reason,)),
        Intent(),
        {"barrier": [Observation(reason, source)]},
    )


type RouteFacts = dict[FieldName, list[Observation]]


def facts(**found: Value | None) -> RouteFacts:
    """What a site route found, by field name. None and empty text were not found.
    Zero and an empty list are found values."""
    fields: RouteFacts = {}
    for name, value in found.items():
        if isinstance(value, str):
            value = " ".join(value.split())
        if value is not None and value != "":
            fields[cast(FieldName, name)] = [Observation(value, "")]
    return fields


def entries(rows: Iterable[tuple[str, str]]) -> tuple[Entry, ...]:
    return tuple(dict.fromkeys(Entry(" ".join(name.split()), href) for name, href in rows))


def amount(price: Price) -> str:
    cents = f"{price.amount:.2f}"
    return cents if float(cents) == price.amount else str(price.amount)


def route_facts(name: str, blocks: Iterable[Block], evidence: RouteFacts) -> RouteFacts:
    """A route's evidence and its typed product facts, with the route as the source."""
    found: RouteFacts = {}
    if product := next((block for block in blocks if isinstance(block, ProductFacts)), None):
        price, rating = product.price, product.rating
        if price and not math.isfinite(price.amount):
            price = None
        if rating is not None and not math.isfinite(rating):
            rating = None
        found = facts(
            price=amount(price) if price else None,
            currency=price.currency if price else None,
            seller=product.seller,
            delivery=product.delivery,
            rating=str(rating) if rating is not None else None,
        )
    return {
        field: [replace(item, source=f"route:{name} {item.source}".rstrip()) for item in items]
        for field, items in (found | evidence).items()
    }


def assess_route(intent: Intent, found: RouteFacts) -> PageExtraction:
    """Apply intent to the facts of a route that kept no page. The page kind follows
    from the facts and adds no requirement that the caller did not ask for."""
    page = Classification("unknown", "low", ("Route evidence unavailable",))
    kinds: tuple[PageKind, ...] = ("resource", "product", "discussion", "listing")
    for kind in kinds:
        required, optional = _CONTRACTS[kind]
        if found.keys() & {*required, *optional} - {"identity"}:
            page = Classification(kind, "high", ("facts from the site reader",))
            break
    return assess(page, replace(intent, kind=intent.kind or "unknown"), found)


def _same_half(a: object, b: object) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except ArithmeticError:
        return a == b


def add_facts(report: PageExtraction, found: RouteFacts) -> PageExtraction:
    """Fill what a page left open with the facts a site reader found in it."""
    fields = dict(report.fields)
    for name, items in found.items():
        if (field := fields.get(name)) is None:
            continue
        # An amount and its currency are one fact: never join two sources' halves.
        other = {"price": "currency", "currency": "price"}.get(name)
        if other and (half := report.fields.get(other)) and half.state != "missing":
            mine = found.get(other)
            if not mine or not _same_half(half.value, mine[0].value):
                continue
        # Several headings leave the item open. The reader knows which one names it.
        named = name == "identity" and any(o.value == items[0].value for o in field.observations)
        headings = all(o.source.startswith("html:/") for o in field.observations)
        if field.state == "missing" or (field.state == "conflicting" and named and headings):
            fields[name] = reconcile(tuple(items))
    return replace(report, fields=fields)


def parse_intent(value: Any) -> Intent:
    if not isinstance(value, dict) or value.keys() - {"kind", "required"}:
        raise ValueError("intent must contain kind or required fields")
    kind = value.get("kind")
    required = value.get("required", [])
    allowed = {
        "quotes",
        *(name for contract in _CONTRACTS.values() for group in contract for name in group),
    }
    if kind is not None and (not isinstance(kind, str) or kind not in _CONTRACTS):
        raise ValueError("unknown intent kind")
    if (
        not isinstance(required, list)
        or len(required) > len(allowed)
        or any(not isinstance(name, str) or name not in allowed for name in required)
    ):
        raise ValueError("unknown or invalid required intent fields")
    return Intent(cast(PageKind | None, kind), tuple(dict.fromkeys(required)))


def publish(report: PageExtraction) -> Extraction:
    def wire(value: Value | None) -> str | int | bool | list[EvidenceRecord] | None:
        if not isinstance(value, tuple):
            return value
        records = []
        for item in value:
            match item:
                case ResourceFile(name, href, file_id):
                    records.append(EvidenceRecord(name, href, file_id))
                case Entry(name, href):
                    records.append(EvidenceRecord(name, href))
                case Quote(text):
                    records.append(EvidenceRecord(text))
                case ReplyRef(post_id, parent_id):
                    records.append(EvidenceRecord("", id=post_id, parent_id=parent_id))
        return records

    def field(item: Evidence) -> ExtractedField:
        alternatives = (
            [
                EvidenceAlternative(obs.value, obs.source)
                for obs in dict.fromkeys(item.observations)
                if not isinstance(obs.value, tuple)
                and (item.state == "conflicting" or obs.value != item.value)
            ][:4]
            if item.state == "conflicting" or isinstance(item.resolved, str)
            else []
        )
        return ExtractedField(
            item.state,
            list(dict.fromkeys(obs.source for obs in item.observations))[:4],
            wire(item.value),
            alternatives,
        )

    return Extraction(
        report.page.kind,
        report.page.confidence,
        list(report.page.reasons),
        list(report.required),
        {name: field(item) for name, item in report.fields.items()},
    )


def _text(node: HtmlElement) -> str:
    return " ".join(" ".join(node.itertext()).split())


def _string(value: Any) -> str:
    return value.strip()[:_MAX_TEXT] if isinstance(value, str) else ""


def _rating_microdata(tree: HtmlElement, site: str) -> list[dict[str, Any]]:
    """Read each rating in its own product scope or featured product title block."""
    scopes = tree.xpath(
        "//*[@itemscope and (@itemtype='https://schema.org/Product' or "
        "@itemtype='http://schema.org/Product')] | //*[@class='featured_product_title_wrapper']"
    )
    products: dict[HtmlElement, dict[str, Any]] = {scope: {"@type": "Product"} for scope in scopes}
    if not products:
        return []
    for node in tree.xpath(
        "//*[@itemprop='name' or @class='featured__title' or "
        "@itemprop='reviewRating' or @itemprop='aggregateRating']"
    ):
        scope = next((parent for parent in node.iterancestors() if parent in products), None)
        if scope is None:
            continue
        product = products[scope]
        key = node.get("itemprop")
        if key in ("reviewRating", "aggregateRating"):
            data = {
                field.get("itemprop"): field.get("content") or _text(field)
                for field in node.xpath(".//*[@itemprop]")
            }
            product.setdefault(key, []).append(data)
        elif node.get("class") == "featured__title":
            product.update(name=_text(node), publisher=site)
        elif node.xpath("ancestor::*[@itemscope][1]") == [scope]:
            product["name"] = node.get("content") or _text(node)
    return list(products.values())


def _source(node: HtmlElement) -> str:
    return "html:" + node.getroottree().getpath(node)[-256:]


def _labelled_file_tables(content: HtmlElement) -> list[HtmlElement]:
    return [
        table
        for table in content.xpath(".//table[caption]")[:_MAX_RECORDS]
        if re.search(r"\b(?:files|downloads)\b", _text(table.find("caption")), re.I)
    ]


def _target(base: str, href: str) -> str:
    if not href or href.startswith("#"):
        return ""
    target = resolve(base, href)
    parts = urlsplit(target)
    if parts.scheme not in {"http", "https"} or parts.username or parts.password or parts.query:
        return ""
    return target


def resource_file(base: str, name: Any, href: Any, file_id: Any) -> ResourceFile | None:
    label = _string(name)
    target = _target(base, _string(href))
    identifier = _string(str(file_id)) if type(file_id) in {str, int} else ""
    return ResourceFile(label, target, identifier) if label and (target or identifier) else None


_SCHEMA_KINDS: dict[str, PageKind] = {
    "Article": "article",
    "NewsArticle": "article",
    "BlogPosting": "article",
    "Product": "product",
    "DiscussionForumPosting": "discussion",
    "ItemList": "listing",
    "Dataset": "resource",
    "DataDownload": "resource",
    "MediaObject": "resource",
}


def _variant_offer(product: dict[str, Any], base: str) -> dict[str, Any] | None:
    """A shop can give the product a canonical URL and each offer its own page URL."""
    offers = product.get("offers")
    if not isinstance(offers, list):
        offers = [offers]
    if len(offers) > _MAX_RECORDS:
        return None
    # A campaign tag on the incoming link does not select a different variant.
    page = urlsplit(base)
    query = "&".join(
        part for part in page.query.split("&") if not part.startswith(("utm=", "utm_"))
    )
    target = page._replace(query=query).geturl()
    match = None
    for offer in offers:
        if not isinstance(offer, dict) or not isinstance(url := offer.get("url"), str):
            return None
        if not (resolved := resolve(base, url)):
            return None
        if resolved in (base, target):
            types = schema_type(offer)
            if "Offer" not in types and not (len(offers) == 1 and "AggregateOffer" in types):
                return None
            if match is not None:
                return None
            match = offer
    return match


def _metadata(
    nodes: list[dict[str, Any]], base: str, headings: tuple[str, ...], site: str
) -> tuple[PageKind, dict[str, Any], list[str]]:
    """Select only a single primary JSON-LD record, never sidebar recommendations."""
    candidates: list[tuple[PageKind, dict[str, Any]]] = []
    bound_names: list[str] = []
    for node in nodes:
        entity = node.get("mainEntity")
        if isinstance(entity, dict) and schema_type(entity):
            node = entity
        kinds = {_SCHEMA_KINDS[t] for t in schema_type(node) if t in _SCHEMA_KINDS}
        if len(kinds) != 1:
            continue
        name = _string(node.get("headline")) or _string(node.get("name"))
        target = _string(node.get("url"))
        kind = kinds.pop()
        if kind == "product":
            if offer := _variant_offer(node, base):
                if target and resolve(base, target) == base.partition("?")[0]:
                    target = base
                node = {**node, "offers": offer}
                if urlsplit(base).query and "Offer" in schema_type(offer):
                    node["sku"] = offer.get("sku")
            elif urlsplit(base).query and node.get("offers"):
                # The product SKU can describe the default option. Without a URL
                # match it cannot pick a price or stock state for this query.
                offers = node["offers"]
                if isinstance(offers, list) and len(offers) == 1:
                    offers = offers[0]
                if (
                    not isinstance(offers, dict)
                    or offers.get("url")
                    or resolve(base, target) != base
                ):
                    node = {**node, "offers": [], "sku": None}
        if target and resolve(base, target) != base:
            continue
        if target and name and name not in bound_names:
            bound_names.append(name)
        if (target and not headings) or (
            name
            and any(
                _title_matches(
                    heading,
                    name,
                    site if target else "",
                    False,
                    product=kind == "product" or not target,
                    exact_subject=True,
                )
                for heading in headings
            )
        ):
            candidates.append((kind, node))
    kind, record = candidates[0] if len(candidates) == 1 else ("unknown", {})
    return kind, record, bound_names


def _files(
    content: HtmlElement,
    tables: list[HtmlElement],
    base: str,
    hinted: bool = False,
) -> tuple[ResourceFile, ...]:
    files: dict[ResourceFile, None] = {}
    anchors = [link for table in tables for link in table.xpath(".//td//a[@href]")][:_MAX_RECORDS]
    explicit = content.xpath(".//a[@download] | .//*[@data-file-id]")[:_MAX_RECORDS]
    if hinted:
        anchors = content.xpath(".//a[@href]")[:_MAX_RECORDS]
    for node in (*explicit, *anchors):
        if node.xpath(".//a[@download]"):
            continue  # The child link is the record; the parent can carry its ID.
        file_id = node.get("data-file-id", "") or node.getparent().get("data-file-id", "")
        download = node.get("download")
        name = _string(download) or _string(_text(node))
        href = _target(base, node.get("href", "")) if node.tag == "a" else ""
        if name and (file_id or href) and (_FILE_NAME.search(name) or download):
            files[ResourceFile(name, href, _string(file_id))] = None
    return tuple(files)[:_MAX_RECORDS]


def _structured(
    value: str | bytes, base: str, heading: str, source: str
) -> list[tuple[str, dict[str, Any]]]:
    """Only explicit page identity allows a nested state or response record to join."""
    if len(value) > _MAX_STRUCTURED_BYTES:
        return []
    try:
        root = json.loads(value)
    except ValueError, RecursionError:
        return []
    queue = [(root, source)]
    found = []
    for record, location in queue:
        if isinstance(record, dict):
            name = _string(record.get("name")) or _string(record.get("title"))
            url = _string(record.get("url"))
            if url and resolve(base, url) == base and (not heading or name == heading):
                found.append((location, record))
            children = record.items()
        elif isinstance(record, list):
            children = enumerate(record)
        else:
            continue
        for key, child in children:
            if len(queue) >= _MAX_RECORDS:
                break
            if isinstance(child, dict | list) and re.fullmatch(r"[a-zA-Z0-9_@-]{1,32}", str(key)):
                queue.append((child, f"{location}/{key}"[:256]))
    return found


def _structured_fields(
    records: list[tuple[str, dict[str, Any]]],
    base: str,
    observations: dict[FieldName, list[Observation]],
) -> None:
    def add(key: FieldName, value: Value, source: str) -> None:
        if len(items := observations.setdefault(key, [])) < _MAX_RECORDS:
            items.append(Observation(value, source))

    metric_keys: dict[str, FieldName] = {
        "likes": "likes",
        "collects": "collects",
        "downloads": "downloads",
        "fileCount": "file_count",
        "views": "views",
        "votes": "votes",
    }
    for source, record in records:
        if name := _string(record.get("name")) or _string(record.get("title")):
            add("identity", name, source)
        for key, field in metric_keys.items():
            count = record.get(key)
            if type(count) is int and 0 <= count < 10**15:
                add(field, count, f"{source}/{key}")
        if licence := _string(record.get("license")):
            add("licence", licence, f"{source}/license")
        dataset = source == "json-ld:primary" and "Dataset" in schema_type(record)
        key = "distribution" if dataset else "files"
        files = record.get(key)
        if dataset and isinstance(files, dict):
            files = [files]
        if not isinstance(files, list) or not 0 < len(files) <= _MAX_RECORDS:
            continue
        named = []
        for raw in files:
            if not isinstance(raw, dict):
                break
            if dataset and "DataDownload" not in schema_type(raw):
                break
            record_file = resource_file(
                base, raw.get("name"), raw.get("contentUrl" if dataset else "url"), raw.get("id")
            )
            if record_file is None:
                break
            named.append(record_file)
        else:
            add("files", tuple(dict.fromkeys(named)), f"{source}/{key}")


def _body(content: HtmlElement) -> bool:
    return sum(len(_text(p)) for p in content.xpath(".//p[not(ancestor::form)]")) >= 80


def _barrier(content: HtmlElement, heading: str, substantive: bool, readable: bool) -> str:
    for form in content.xpath(".//form")[:_MAX_RECORDS]:
        if readable and form.xpath("ancestor::header | ancestor::*[@role='banner']"):
            continue
        text = _text(form)
        if form.xpath(".//input[@type='password']") and _LOGIN.search(f"{heading} {text}"):
            if not substantive or re.search(
                r"\b(?:sign|log) in to (?:read|view|continue)\b", text, re.I
            ):
                return "login required"
    if not substantive and _CAPTCHA_PROMPT.search(heading or _text(content)[:256]):
        if content.xpath(".//form | .//iframe[contains(@src, 'captcha')] | .//*[@data-sitekey]"):
            return "CAPTCHA required"
    return ""


# RTINGS sends a review with an empty box that its script fills with the article.
_RTINGS_REVIEW = re.compile(r"/[^/]+/reviews/(?!best/)[^/]+/[^/]+/?")
_UNREAD_REVIEW = "Incomplete page: the review is filled in by script and was not read"


def is_rtings_review(url: str) -> bool:
    parts = urlsplit(url)
    return parts.hostname in {"rtings.com", "www.rtings.com"} and bool(
        _RTINGS_REVIEW.fullmatch(parts.path)
    )


def _entries(content: HtmlElement, base: str) -> tuple[Entry, ...]:
    entries = {}
    for link in content.xpath(".//li/a[@href] | .//article//h2/a[@href]")[:_MAX_RECORDS]:
        name, href = _string(_text(link)), _target(base, link.get("href", ""))
        if name and href and href not in entries:
            entries[href] = Entry(name, href)
    return tuple(entries.values())


def _number(raw: str) -> int | None:
    return int(raw.replace(",", "")) if re.fullmatch(_NUMBER, raw) else None


def _metrics(content: HtmlElement) -> dict[FieldName, list[Observation]]:
    fields: dict[FieldName, list[Observation]] = {}

    def record(label: str, raw: str, node: HtmlElement) -> None:
        key = _METRICS.get(label.casefold())
        count = _number(raw)
        if key and (count is not None or raw.casefold() in _UNAVAILABLE):
            if len(items := fields.setdefault(key, [])) < _MAX_RECORDS:
                items.append(Observation(count, _source(node)))

    for node in content.xpath(".//dt[following-sibling::*[1][self::dd]] | .//th"):
        value = node.getnext()
        if value is not None and value.tag in {"dd", "td"}:
            record(_text(node).strip(" :"), _text(value), value)
    for node in content.xpath(".//p | .//li | .//tr"):
        match = _METRIC_LINE.fullmatch(_text(node))
        if match:
            record(match[1] or match[4], match[2] or match[3], node)
    return fields


def assess(
    page: Classification,
    intent: Intent,
    observations: dict[FieldName, list[Observation]],
    ready: tuple[FieldName, str] | None = None,
    item: str = "",
    *,
    identity: Evidence | None = None,
    heading: Evidence | None = None,
) -> PageExtraction:
    """Apply intent to the observations from this reply's primary item."""
    access = page.kind == "access_barrier"
    required, optional = _CONTRACTS[page.kind if access else intent.kind or page.kind]
    if not access:
        if intent.kind is None:
            if page.kind == "unknown" and ready is not None:
                required = (ready[0],)
            elif page.kind == "listing" and "quotes" in observations:
                required = ("quotes",)
        required = tuple(dict.fromkeys((*required, *intent.required)))
    fields = {name: reconcile(tuple(values)) for name, values in observations.items()}
    if identity is not None:
        fields["identity"] = identity
    if heading is not None:
        fields["heading"] = heading
    disagreements = (
        name
        for name, field in fields.items()
        if field.state == "conflicting" or isinstance(field.resolved, str)
    )
    optional = tuple(
        name for name in dict.fromkeys((*optional, *disagreements)) if name not in required
    )
    fields = {name: fields.get(name, Evidence("missing")) for name in (*required, *optional)}
    return PageExtraction(page, required, optional, fields, ready, item)


_TITLE_JOINERS = {"a", "an", "and", "for", "of", "the", "to"}
_TITLE_ARTICLES = {"a", "an", "the"}
_ORDERED_TITLE_WORDS = {
    "to",
    "from",
    "via",
    "versus",
    "vs",
    "against",
    "than",
    "vers",
    "contre",
    "из",
    "к",
    "против",
    "<",
    ">",
    "=",
}
_PROMOTIONAL_LEAD_INS = {
    "free",
    "gratuit",
    "gratuite",
    "бесплатный",
    "бесплатная",
    "бесплатные",
    "бесплатно",
}
_TITLE_BREAK = re.compile(r"(\s*[|·•]\s*|:\s+|\s+[-\u2013\u2014]\s+)")
_HEADING_DASH = re.compile(r"(?<=\w)(?:\s+-\s+|\s*[\u2013\u2014]\s*)(?=\w)")
_YEAR_RANGE = re.compile(r"(?<![\w.])([0-9]{4})\s*[-\u2013\u2014]\s*([0-9]{4})(?![\w.])")
_FILE_SIZE_NOTE = re.compile(r"\s+\((?:[a-z]{1,8},\s*)?\d+(?:[.,]\d+)?\s*[kmgt]?i?b\)$")
_HIDDEN_CLASSES = {"sr-only", "visually-hidden"}


def _title_words(value: str) -> list[str]:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = re.sub(r"(?<=\w)['\u2019](?=\w)", "", value)
    # Keep combining marks and dots inside versions or decimal numbers.
    return "".join(
        char
        if char.isalnum()
        or unicodedata.category(char).startswith("M")
        or (
            char == "."
            and index
            and value[index - 1].isalnum()
            and value[index + 1 : index + 2].isdigit()
        )
        else f" {char} "
        if char in "<>="
        else " "
        for index, char in enumerate(value)
    ).split()


def _title_part_spans(separators: list[str], dash_count: int) -> Iterator[tuple[int, int]]:
    """Yield single parts and spans joined by no more dashes than the heading uses."""
    for start in range(len(separators) + 1):
        yield start, start + 1
        for end in range(start + 1, min(len(separators) + 1, start + dash_count + 1)):
            if separators[end - 1].strip() not in {"-", "\u2013", "\u2014"}:
                break
            yield start, end + 1


def _title_matches(
    heading: str,
    title: str,
    site: str,
    downloadable: bool,
    *,
    product: bool = False,
    exact_subject: bool = False,
) -> bool:
    """Look for the same subject within a metadata label and its decoration."""
    label = _title_words(heading)
    if label and label == _title_words(title):
        return True
    normalized = unicodedata.normalize("NFKC", title).casefold()
    if downloadable:
        normalized = _FILE_SIZE_NOTE.sub("", normalized.rstrip())
    site_words = _title_words(site)
    pieces = _TITLE_BREAK.split(normalized)
    parts = [_title_words(part) for part in pieces[::2]]
    if len(parts) > 1 and site_words and parts[0] == site_words:
        parts = parts[1:]
        pieces = pieces[2:]
    elif len(parts) > 1 and site_words and parts[-1] == site_words:
        parts = parts[:-1]
        pieces = pieces[:-2]
    words = [word for part in parts for word in part]
    if label and label == words:
        return True
    if product:
        # A separate qualifier can encode a variant even when it shares no words
        # with the product name. Only strip a declared site name on products.
        return False
    if [word for word in label if any(map(str.isdigit, word))] != [
        word for word in words if any(map(str.isdigit, word))
    ]:
        return False
    # Match the complete heading across delimiters before interpreting separate
    # pieces as decorations. A decoration cannot repeat part of the subject.
    for start in range(len(parts)):
        matched: list[str] = []
        for end in range(start, len(parts)):
            matched.extend(parts[end])
            if matched != label[: len(matched)]:
                break
            if matched == label and not set(label).intersection(
                word for extra in (*parts[:start], *parts[end + 1 :]) for word in extra
            ):
                return True
    if exact_subject:
        return False
    # Download wording can move around the subject or into a separate title part.
    download_action = downloadable and label[-2:] == ["to", "download"] and "download" in words
    ordered_label = label[:-2] if download_action else label
    dash_count = len(_HEADING_DASH.findall(heading))
    ordered_words = _ORDERED_TITLE_WORDS.intersection(ordered_label)
    ordered = bool(ordered_words or dash_count)
    label_starts_with_endpoint = (
        len(ordered_label) > 1
        and ordered_label[0] == "a"
        and ordered_label[1] in _ORDERED_TITLE_WORDS
    )
    year_range = _YEAR_RANGE.search(heading) if dash_count == 1 and not ordered_words else None
    year_subject = _title_words(_YEAR_RANGE.sub(" ", heading)) if year_range else []
    ordered_subject = (
        ordered_label[1:]
        if ordered_label and ordered_label[0] in _TITLE_ARTICLES and not label_starts_with_endpoint
        else ordered_label
    )

    def same_order(part: list[str]) -> bool:
        if not ordered:
            return not _ORDERED_TITLE_WORDS.intersection(part)
        # Allow an omitted "to" while retaining the content order and the
        # position and spelling of any directional or comparison words supplied.
        subject_words = (
            ordered_subject if "to" in part else [word for word in ordered_subject if word != "to"]
        )
        candidate = [word for word in part if not (download_action and word == "download")]
        if (
            candidate
            and candidate[0] in _TITLE_ARTICLES
            and not (candidate[0] == "a" and ordered_subject[:1] == ["a"])
        ):
            candidate = candidate[1:]
        # A leading "A" may still be an article when the candidate keeps the full remainder.
        return subject_words == candidate or (
            label_starts_with_endpoint and candidate == ordered_subject[1:]
        )

    subject = Counter(word for word in label if word not in _TITLE_JOINERS)
    for start, end in _title_part_spans(pieces[1::2], dash_count):
        part = [word for extra in parts[start:end] for word in extra]
        outside = {word for extra in (*parts[:start], *parts[end:]) for word in extra}
        # An ordered year pair can move intact if the remaining subject keeps its order.
        if year_range and year_subject and not subject.keys() & outside:
            raw_part = "".join(pieces[2 * start : 2 * end - 1])
            other_range = _YEAR_RANGE.search(raw_part)
            if (
                other_range
                and other_range.groups() == year_range.groups()
                and _title_words(_YEAR_RANGE.sub(" ", raw_part)) == year_subject
            ):
                return True
        if download_action and part[-2:] == ["to", "download"]:
            part = [*part[:-2], "download"]
        core = [word for word in part if word not in _TITLE_JOINERS]
        if subject and Counter(core) == subject and same_order(part):
            # A second label sharing the subject may name a competing item.
            if not subject.keys() & outside:
                return True
        if downloadable and (len(parts) > 1 or ordered or download_action):
            # Named downloads can corroborate a label with a promotional lead-in. Any
            # remaining subject words must appear in the adjacent metadata.
            shared = [word for word in core if word in subject]
            lead = core[: -len(shared)]
            if (
                len(set(shared)) >= 2
                and core[-len(shared) :] == shared
                and all(word in _PROMOTIONAL_LEAD_INS for word in lead)
                and same_order([word for word in part if word not in lead])
                and subject <= Counter(word for word in words if word not in _TITLE_JOINERS)
                and Counter(shared) <= subject
                and not set(shared) & outside
            ):
                return True
    return False


def visible(node: HtmlElement) -> bool:
    for element in (node, *node.iterancestors()):
        style = re.sub(r"\s+", "", element.get("style", "")).casefold()
        if (
            "hidden" in element.attrib
            or element.get("aria-hidden") == "true"
            or _HIDDEN_STYLE.search(style)
            or _HIDDEN_CLASSES.intersection(element.get("class", "").split())
        ):
            return False
    return True


def _heading_candidates(
    content: HtmlElement, bound_titles: dict[str, None], site: str, downloadable: bool
) -> list[tuple[HtmlElement, HtmlElement, str]]:
    candidates: list[tuple[HtmlElement, HtmlElement, str]] = []
    page_headers: list[tuple[HtmlElement, HtmlElement, str]] = []
    for node in content.xpath(".//h1[not(ancestor::*[@role='banner'])]")[:_MAX_RECORDS]:
        if not visible(node):
            continue
        # Keep the tails of hidden descendants while reading the visible label.
        for child in node.xpath(".//*"):
            if child.getparent() is not None and not visible(child):
                child.drop_tree()
        label = _string(_text(node))
        if not label:
            continue
        if headers := node.xpath("ancestor::header[parent::body]"):
            if node.xpath("ancestor::a") or headers[0].xpath(".//nav | .//h1//a"):
                continue
            if _title_words(label) == _title_words(site) or not (
                downloadable
                or any(_title_matches(label, title, site, False) for title in bound_titles)
            ):
                continue
            page_headers.append((node, content, label))
            continue
        scope = next(
            (
                parent
                for parent in node.iterancestors()
                if parent.tag in {"main", "article", "section"}
            ),
            content,
        )
        candidates.append((node, scope, label))
    return candidates or page_headers


def _subordinate_heading(scope: HtmlElement, preceding_scopes: set[HtmlElement]) -> bool:
    if scope.tag != "section":
        return False
    for parent in scope.iterancestors():
        if parent in preceding_scopes:
            return True
        if parent.tag == "article":
            break
    return False


def _title_evidence(
    observations: tuple[Observation, ...],
    heading: Observation | None,
    site: str,
    downloadable: bool,
    *,
    product: bool,
) -> Evidence:
    evidence = reconcile(observations)
    if (
        evidence.state == "conflicting"
        and heading
        and isinstance(label := heading.value, str)
        and len(label) < _MAX_TEXT
        and label.casefold()
        not in {"home", "welcome", "untitled", "download", "downloads", "files", site.casefold()}
        and all(
            obs.value == label
            or (
                obs.source in {"html:og:title", "html:title", "json-ld:name", "json-ld:primary"}
                and isinstance(obs.value, str)
                and len(obs.value) < _MAX_TEXT
                and _title_matches(
                    label,
                    obs.value,
                    site,
                    downloadable,
                    product=product,
                    exact_subject=obs.source.startswith("json-ld:"),
                )
            )
            for obs in observations
        )
    ):
        return Evidence("present", observations, label)
    return evidence


def inspect_html(
    html: str,
    base: str,
    intent: Intent,
    observed: tuple[Captured, ...] = (),
    primary: dict[FieldName, list[Observation]] | None = None,
    files_container: str = "",
) -> PageExtraction:
    """Read HTML structure and matching metadata without fetching or rendering."""
    try:
        tree = fromstring(html, parser=HTMLParser(no_network=True), base_url=base)
    except etree.ParserError, ValueError:
        page = (
            Classification("resource", "high", ("named download records",))
            if primary and primary.get("files")
            else Classification("unknown", "low", ("unreadable HTML",))
        )
        return assess(page, intent, primary or {})
    if tree.xpath(
        "boolean(//head/title[normalize-space(.) = 'Just a moment...']"
        " and //head/meta[@http-equiv='content-security-policy'"
        " and contains(@content, 'https://challenges.cloudflare.com')]"
        " and //body//noscript//*[@id='challenge-error-text'])"
    ):
        return access_barrier(CLOUDFLARE_CHALLENGE_REASON, "html:body")
    mains = tree.xpath(
        "(//main | //*[@role='main'])[not(ancestor-or-self::*[@hidden or @aria-hidden='true'])]"
    )
    content = mains[0] if len(mains) == 1 else tree
    # Exclude navigation, hidden templates, and subordinate content when looking
    # for evidence. The original HTML still goes to the established converter.
    for node in content.xpath(
        ".//nav | .//aside | .//footer | .//style | .//template | "
        ".//noscript | .//*[@hidden or @aria-hidden='true']"
    ):
        node.drop_tree()
    meta_titles = tree.xpath("//head/meta[@property='og:title']/@content")[:_MAX_RECORDS]
    meta_urls = tree.xpath("//head/meta[@property='og:url']/@content")[:2]
    site_names = tree.xpath("//head/meta[@property='og:site_name']/@content")[:2]
    site = _string(site_names[0]) if len(site_names) == 1 else ""
    bound_titles = (
        dict.fromkeys(map(_string, meta_titles))
        if len(meta_urls) == 1 and resolve(base, meta_urls[0]) == base
        else {}
    )
    tables = _labelled_file_tables(content)
    files = _files(content, tables, base)
    candidates = _heading_candidates(content, bound_titles, site, bool(files))
    nodes = list(jsonld.nodes(tree, _MAX_RECORDS))
    kind, metadata, bound_names = _metadata(
        nodes, base, tuple(label for _, _, label in candidates), site
    )
    product = kind == "product" or intent.kind == "product"
    alternate_headings: tuple[Observation, ...] = ()
    if len(candidates) > 1:
        structured_label = _string(metadata.get("headline")) or _string(metadata.get("name"))
        separate_scopes = len({scope for _, scope, _ in candidates}) > 1
        og_title = next(iter(bound_titles)) if len(bound_titles) == 1 else ""
        supported = {
            node
            for node, _, label in candidates
            if (
                structured_label
                and _title_matches(
                    label, structured_label, site, False, product=product, exact_subject=True
                )
            )
            or (
                og_title
                and (
                    _title_words(label) == _title_words(og_title)
                    or (
                        separate_scopes
                        and _title_matches(
                            label, og_title, site, False, product=product, exact_subject=True
                        )
                    )
                )
            )
        }
        # Uncorroborated subsections under a preceding heading describe a part
        # of that item. Nested articles can describe separate items.
        scopes: set[HtmlElement] = set()
        relevant: list[tuple[HtmlElement, HtmlElement, str]] = []
        for node, scope, label in candidates:
            if node in supported or not _subordinate_heading(scope, scopes):
                relevant.append((node, scope, label))
                scopes.add(scope)
        candidates = relevant
        if len(supported) == 1:
            alternate_headings = tuple(
                Observation(label, _source(node))
                for node, _, label in candidates
                if node not in supported
            )
            candidates = [candidate for candidate in candidates if candidate[0] in supported]
        elif len(candidates) > 1:
            kind, metadata = "unknown", {}
    headings = [Observation(label, _source(node)) for node, _, label in candidates]
    heading = candidates[0][2] if len(candidates) == 1 else ""
    ratings = read_ratings(nodes, _rating_microdata(tree, site))
    structured = [("json-ld:primary", metadata)] if metadata else []
    if len(headings) < 2:
        for script in tree.xpath("//script[@type='application/json']")[:8]:
            structured.extend(_structured(script.text or "", base, heading, _source(script)))
        for capture in observed:
            media = capture.content_type.partition(";")[0].strip().lower()
            if media == "application/json" or media.endswith("+json"):
                label = urlsplit(capture.url).path
                structured.extend(_structured(capture.body, base, heading, f"observed:{label}"))
    scripts = content.xpath(".//script")
    for node in scripts:
        node.drop_tree()
    substantive = _body(content)
    entries = _entries(content, base)
    if reason := _barrier(content, heading, substantive, substantive or bool(files or entries)):
        return access_barrier(reason, _source(content))
    boxes = content.xpath(".//*[@data-vue='ProductVuePage']") if is_rtings_review(base) else []
    # Visitors' comments under an empty box are no review, so prose elsewhere does not count.
    unread = _UNREAD_REVIEW if boxes and not _text(boxes[0]) else ""

    observations = _metrics(content)
    for name, values in (primary or {}).items():
        observations.setdefault(name, []).extend(values)

    def add(name: FieldName, value: Value | None, source: str) -> None:
        observations.setdefault(name, []).append(Observation(value, source))

    # A route's own rating stands. The customers' average goes before a reviewer's score.
    if not observations.get("rating") and (score := ratings.customers or ratings.review):
        add("rating", str(score.value), score.source)
    if headings:
        for name in ("identity", "heading"):
            observations.setdefault(name, [])[0:0] = headings
        # An explicitly page-bound structured name can disagree with the heading
        # without donating the other item's files, price or metrics.
        for name in bound_names[:_MAX_RECORDS]:
            if name != heading:
                add("identity", name, "json-ld:name")
    elif name := _string(metadata.get("name")):
        add("identity", name, "json-ld:name")
    if substantive:
        add("body", True, _source(content))
    for title in bound_titles:
        if title:
            add("identity", title, "html:og:title")
    if heading and len(doc_titles := tree.xpath("//head/title/text()")[:2]) == 1:
        title = _string(doc_titles[0])
        if title != heading and (
            title in bound_titles
            or _title_matches(
                heading,
                title,
                site,
                bool(files),
                product=product,
            )
        ):
            add("identity", title, "html:title")

    quotes = tuple(
        dict.fromkeys(
            Quote(text)
            for node in content.xpath(
                ".//blockquote | "
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' quote ')]"
                "//*[contains(concat(' ', normalize-space(@class), ' '), ' text ')]"
            )[:_MAX_RECORDS]
            if (text := _string(_text(node)))
        )
    )
    # A named, empty quote mount plus scripts suggests what is still loading.
    # This is readiness evidence only. It supplies no quote or page classification.
    quote_mount = bool(scripts) and any(
        not _text(node)
        and re.search(r"quote.*(?:placeholder|list|results)", node.get("id", ""), re.I)
        for node in content.xpath(".//*[@id]")
    )
    root_post = content.xpath(".//article[@id][.//p]")[0:1]
    replies = tuple(
        ReplyRef(_string(node.get("id")), _string(node.get("data-parent-id")))
        for node in content.xpath(".//*[@id and @data-parent-id]")[:_MAX_RECORDS]
        if _text(node)
    )
    empty = {
        _text(node).casefold().rstrip(".") for node in content.xpath(".//p | .//*[@role='status']")
    }
    if files:
        add("files", files, "html:download records")
    _structured_fields(structured, base, observations)
    distributions = [
        record
        for observation in observations.get("files", ())
        if observation.source == "json-ld:primary/distribution"
        and isinstance(observation.value, tuple)
        for record in observation.value
        if isinstance(record, ResourceFile)
    ]
    if distributions and not files:
        names = {record.name for record in distributions}
        links = tuple(
            dict.fromkeys(
                ResourceFile(name, href)
                for link in content.iter("a")
                if (name := _string(_text(link))) in names
                and (href := _target(base, link.get("href", "")))
            )
        )
        if {record.name for record in links} == names:
            add("files", links, "html:download links named in distribution")
    ready: tuple[FieldName, str] | None = None
    if files_container and (intent.kind == "resource" or "files" in intent.required or tables):
        if reconcile(tuple(observations.get("files", ()))).state == "missing":
            nodes = content.xpath(".//*[@id=$name]", name=files_container)
            if content.get("id") == files_container:
                nodes.insert(0, content)
            if len(nodes) == 1:
                if located := _files(nodes[0], [], base, hinted=True):
                    add("files", located, _source(nodes[0]))
                elif nodes[0].get("aria-busy") == "true":
                    ready = ("files", f"#{files_container} a[href]")
    if not ready and tables and not observations.get("files"):
        ready = ("files", _FILE_SELECTOR)
    if len(quotes) >= 2 or (quotes and "quotes" in intent.required):
        add("quotes", quotes, "html:quote text")
    elif quote_mount:
        ready = ("quotes", _QUOTE_SELECTOR)
    elif (
        not ready
        and not substantive
        and (
            content.get("aria-busy") == "true"
            or content.xpath(".//main[@aria-busy='true'] | .//article[@aria-busy='true']")
            or any(
                re.fullmatch(r"loading[.…\s]*", _text(node), re.I)
                for node in content.xpath(".//*[@aria-busy='true']")
            )
        )
    ):
        ready = ("body", "main p, article p, [role='main'] p")
    if len(entries) >= 2 or (kind == "listing" and entries) or "no results" in empty:
        add("entries", entries, "html:item links" if entries else "html:empty results")
    if root_post and (replies or "no replies" in empty or kind == "discussion"):
        root = root_post[0]
        add("root_post", _string(root.get("id")), _source(root))
        known = {root.get("id"), *(reply.post_id for reply in replies)}
        if replies and all(
            reply.parent_id in known and reply.parent_id != reply.post_id for reply in replies
        ):
            add("replies", replies, "html:reply parent IDs")
        elif not replies and "no replies" in empty:
            add("replies", (), "html:empty replies")

    if kind == "product":
        raw_offers = metadata.get("offers")
        offers = raw_offers if isinstance(raw_offers, list) else [raw_offers]
        only = offers[0] if len(offers) == 1 and isinstance(offers[0], dict) else {}
        sku = _string(metadata.get("sku")) or _string(only.get("sku"))
        if sku:
            add("variant", sku, "json-ld:sku")
        for node in content.xpath(".//meta[@itemprop='sku']")[:_MAX_RECORDS]:
            if selected := _string(node.get("content")):
                add("variant", selected, _source(node))
        variant = reconcile(tuple(observations.get("variant", ())))
        individual = [
            offer
            for offer in offers[:_MAX_RECORDS]
            if isinstance(offer, dict)
            and "Offer" in (types := schema_type(offer))
            and "AggregateOffer" not in types
        ]
        discontinued = urlsplit(base).hostname in {
            "laptopsdirect.co.uk",
            "www.laptopsdirect.co.uk",
        } and content.xpath(
            ".//*[@id='productpagewrapper']//*[@id='topcontent']"
            "//p[normalize-space(.)='This product is no longer available.']"
        )
        if discontinued:
            add("price", None, "html:product discontinued")
        elif only.get("price") is None and str(only.get("availability")).endswith("/Discontinued"):
            add("price", None, "json-ld:offers.availability")
            if re.fullmatch(r"[A-Z]{3}", currency := _string(only.get("priceCurrency"))):
                add("currency", currency, "json-ld:offers.priceCurrency")
        elif variant.state != "conflicting" and individual and len(individual) == len(offers):
            selected_offers = [
                offer
                for offer in individual
                if not variant.value
                or not (offer_sku := _string(offer.get("sku")))
                or offer_sku == variant.value
            ]
            if len(selected_offers) == 1 and len(offers) > 1 and selected_offers[0].get("sku"):
                # Give the facts block the same unambiguous SKU as the price field.
                metadata = {**metadata, "offers": selected_offers[0]}
            prices = [offer.get("price") for offer in selected_offers]
            currencies = [_string(offer.get("priceCurrency")) for offer in selected_offers]
            valid_currencies = all(re.fullmatch(r"[A-Z]{3}", currency) for currency in currencies)
            if all(
                type(price) in {str, int, float}
                and re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,6})?", str(price))
                for price in prices
            ):
                amounts: dict[Decimal, str] = {}
                for price in prices:
                    text = str(price)
                    amounts.setdefault(Decimal(text), text)
                for item in observations.get("price", ()):
                    # A route can write the same amount with other decimals.
                    if isinstance(item.value, str) and Decimal(item.value) in amounts:
                        amounts[Decimal(item.value)] = item.value
                if (
                    len(amounts) > 1
                    or len(prices) == 1
                    or (valid_currencies and len(set(currencies)) == 1)
                ):
                    for text in amounts.values():
                        add("price", text, "json-ld:offers.price")
            if valid_currencies:
                for currency in currencies:
                    add("currency", currency, "json-ld:offers.priceCurrency")

    if observations.get("files"):
        page = Classification("resource", "high", ("named download records",))
    elif heading and tables:
        page = Classification("resource", "medium", ("labelled file table",))
    elif "root_post" in observations:
        page = Classification("discussion", "high", ("thread root and reply structure",))
    elif (
        kind in {"article", "unknown"}
        and heading
        and substantive
        and (content.tag == "article" or content.xpath(".//article"))
    ):
        page = Classification("article", "high", ("article heading and paragraphs",))
    elif kind != "unknown":
        page = Classification(kind, "medium", ("matching structured metadata",))
    elif "entries" in observations or "quotes" in observations:
        page = Classification(
            "listing",
            "medium",
            (
                "distinct quote text"
                if "quotes" in observations
                else "distinct item links or explicit empty results",
            ),
        )
    else:
        page = Classification("unknown", "low", ("insufficient page structure",))
    identity = _title_evidence(
        tuple(observations.get("identity", ())),
        headings[0] if heading and len(mains) <= 1 else None,
        site,
        bool(files),
        product=product,
    )
    heading_evidence = None
    if alternate_headings:
        heading_evidence = Evidence("present", (*headings, *alternate_headings), heading)
        identity = Evidence(
            identity.state, (*identity.observations, *alternate_headings), identity.value
        )
    report = assess(
        page,
        intent,
        observations,
        ready,
        heading or _string(metadata.get("name")),
        identity=identity,
        heading=heading_evidence,
    )
    return replace(
        report,
        unread=unread,
        product=metadata if kind == "product" else {},
        ratings=ratings,
    )
