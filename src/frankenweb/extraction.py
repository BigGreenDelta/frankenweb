"""Page evidence from one response, before the main-content selector runs."""

import json
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from lxml import etree
from lxml.html import HtmlElement, HTMLParser, fromstring

from .envelope.urls import resolve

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
        "next_page",
        "barrier",
        "preview",
        "rating",
    ]
    | Metric
)
type Confidence = Literal["high", "medium", "low"]
type FieldState = Literal["present", "missing", "unavailable", "conflicting"]


@dataclass(frozen=True)
class Intent:
    """Internal read intent. Explicit requirements extend the selected page contract."""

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
class ReplyRef:
    post_id: str
    parent_id: str


type Value = str | int | bool | tuple[ResourceFile, ...] | tuple[Entry, ...] | tuple[ReplyRef, ...]


@dataclass(frozen=True)
class Observation:
    """None records explicit unavailability. Absence of observations means missing."""

    value: Value | None
    source: str


@dataclass(frozen=True)
class Evidence:
    state: FieldState
    observations: tuple[Observation, ...] = ()

    @property
    def value(self) -> Value | None:
        return self.observations[0].value if self.state == "present" else None


def reconcile(observations: tuple[Observation, ...]) -> Evidence:
    """Resolve a field within one item and one capture."""
    if not observations:
        return Evidence("missing")
    if any(
        type(item.value) is not type(observations[0].value) or item.value != observations[0].value
        for item in observations
    ):
        return Evidence("conflicting", observations)
    return Evidence("unavailable" if observations[0].value is None else "present", observations)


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
_MAX_RECORDS = 64
_MAX_TEXT = 512


def _text(node: HtmlElement) -> str:
    return " ".join(" ".join(node.itertext()).split())


def _string(value: Any) -> str:
    return value.strip()[:_MAX_TEXT] if isinstance(value, str) else ""


def _source(node: HtmlElement) -> str:
    return "html:" + node.getroottree().getpath(node)[-256:]


def _labelled_file_tables(content: HtmlElement) -> list[HtmlElement]:
    return [
        table
        for table in content.xpath(".//table[caption]")[:_MAX_RECORDS]
        if re.search(r"\b(?:files|downloads)\b", _text(table.find("caption")), re.I)
    ]


def _target(base: str, href: str) -> str:
    if href.startswith("#"):
        return ""
    target = resolve(base, href)
    parts = urlsplit(target)
    if parts.scheme not in {"http", "https"} or parts.username or parts.password or parts.query:
        return ""
    return target


def _schema_type(node: dict[str, Any]) -> set[str]:
    raw = node.get("@type", [])
    values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return {name.rsplit("/", 1)[-1] for name in values if isinstance(name, str)}


_SCHEMA_KINDS: dict[str, PageKind] = {
    "Article": "article",
    "NewsArticle": "article",
    "BlogPosting": "article",
    "Product": "product",
    "DiscussionForumPosting": "discussion",
    "ItemList": "listing",
    "DataDownload": "resource",
    "MediaObject": "resource",
}


def _metadata(tree: HtmlElement, base: str, heading: str) -> tuple[PageKind, dict[str, Any]]:
    """Select only a single primary JSON-LD record, never sidebar recommendations."""
    candidates: list[tuple[PageKind, dict[str, Any]]] = []
    for script in tree.xpath("//script[@type='application/ld+json']")[:_MAX_RECORDS]:
        try:
            doc = json.loads(script.text or "")
        except ValueError, RecursionError:
            continue
        records = doc if isinstance(doc, list) else [doc]
        for record in records[:_MAX_RECORDS]:
            if not isinstance(record, dict):
                continue
            graph = record.get("@graph")
            nodes = graph if isinstance(graph, list) else [record]
            for node in nodes[:_MAX_RECORDS]:
                if not isinstance(node, dict):
                    continue
                entity = node.get("mainEntity")
                if isinstance(entity, dict) and _schema_type(entity):
                    node = entity
                kinds = {_SCHEMA_KINDS[t] for t in _schema_type(node) if t in _SCHEMA_KINDS}
                if len(kinds) != 1:
                    continue
                name = _string(node.get("headline")) or _string(node.get("name"))
                target = _string(node.get("url"))
                if target and resolve(base, target) != base:
                    continue
                if (name and name.casefold() == heading.casefold()) or (target and not heading):
                    candidates.append((kinds.pop(), node))
    return candidates[0] if len(candidates) == 1 else ("unknown", {})


def _files(content: HtmlElement, tables: list[HtmlElement], base: str) -> tuple[ResourceFile, ...]:
    files: dict[ResourceFile, None] = {}
    anchors = [link for table in tables for link in table.xpath(".//td//a[@href]")][:_MAX_RECORDS]
    explicit = content.xpath(".//a[@download] | .//*[@data-file-id]")[:_MAX_RECORDS]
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


def _body(content: HtmlElement) -> bool:
    return sum(len(_text(p)) for p in content.xpath(".//p[not(ancestor::form)]")) >= 80


def _barrier(content: HtmlElement, heading: str, substantive: bool) -> str:
    for form in content.xpath(".//form")[:_MAX_RECORDS]:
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
) -> PageExtraction:
    """Apply intent to the observations from this reply's primary item."""
    access = page.kind == "access_barrier"
    required, optional = _CONTRACTS[page.kind if access else intent.kind or page.kind]
    if not access:
        required = tuple(dict.fromkeys((*required, *intent.required)))
    optional = tuple(name for name in optional if name not in required)
    fields = {name: reconcile(tuple(observations.get(name, ()))) for name in (*required, *optional)}
    return PageExtraction(page, required, optional, fields)


def inspect_html(html: str, base: str, intent: Intent) -> PageExtraction:
    """Read HTML structure and matching metadata without fetching or rendering."""
    try:
        tree = fromstring(html, parser=HTMLParser(no_network=True), base_url=base)
    except etree.ParserError, ValueError:
        return assess(Classification("unknown", "low", ("unreadable HTML",)), intent, {})
    mains = tree.xpath("//main | //*[@role='main']")
    content = mains[0] if len(mains) == 1 else tree
    # Exclude navigation, hidden templates, and subordinate content when looking
    # for evidence. The original HTML still goes to the established converter.
    for node in content.xpath(
        ".//nav | .//aside | .//footer | .//style | .//template | "
        ".//noscript | .//*[@hidden or @aria-hidden='true']"
    ):
        node.drop_tree()
    head = content.find(".//h1")
    heading = _string(_text(head)) if head is not None else ""
    kind, metadata = _metadata(tree, base, heading)
    for node in content.xpath(".//script"):
        node.drop_tree()
    substantive = _body(content)
    if reason := _barrier(content, heading, substantive):
        return assess(
            Classification("access_barrier", "high", (reason,)),
            intent,
            {"barrier": [Observation(reason, _source(content))]},
        )

    observations = _metrics(content)

    def add(name: FieldName, value: Value, source: str) -> None:
        observations.setdefault(name, []).append(Observation(value, source))

    if heading:
        add("identity", heading, _source(head))
        add("heading", heading, _source(head))
    elif name := _string(metadata.get("name")):
        add("identity", name, "json-ld:name")
    if substantive:
        add("body", True, _source(content))

    tables = _labelled_file_tables(content)
    files = _files(content, tables, base)
    entries = _entries(content, base)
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
        sku = _string(metadata.get("sku"))
        if sku:
            add("variant", sku, "json-ld:sku")
        for node in content.xpath(".//meta[@itemprop='sku']")[:_MAX_RECORDS]:
            if selected := _string(node.get("content")):
                add("variant", selected, _source(node))
        offer = metadata.get("offers")
        variant = reconcile(tuple(observations.get("variant", ())))
        if (
            sku
            and variant.value == sku
            and isinstance(offer, dict)
            and "Offer" in _schema_type(offer)
        ):
            price = offer.get("price")
            currency = _string(offer.get("priceCurrency"))
            if type(price) in {str, int, float} and re.fullmatch(
                r"[0-9]{1,15}(?:\.[0-9]{1,6})?", str(price)
            ):
                add("price", str(price), "json-ld:offers.price")
            if re.fullmatch(r"[A-Z]{3}", currency):
                add("currency", currency, "json-ld:offers.priceCurrency")

    if files:
        page = Classification("resource", "high", ("named download records",))
    elif heading and tables:
        page = Classification("resource", "medium", ("labelled file table",))
    elif "root_post" in observations:
        page = Classification("discussion", "high", ("thread root and reply structure",))
    elif kind != "unknown":
        page = Classification(kind, "medium", ("matching structured metadata",))
    elif heading and substantive and (content.tag == "article" or content.xpath(".//article")):
        page = Classification("article", "high", ("article heading and paragraphs",))
    elif "entries" in observations:
        page = Classification(
            "listing", "medium", ("distinct item links or explicit empty results",)
        )
    else:
        page = Classification("unknown", "low", ("insufficient page structure",))
    return assess(page, intent, observations)
