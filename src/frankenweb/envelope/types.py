"""Result envelope types (plan 8.2). Data only: rendering, cutting and cursors are in
render.py, sections.py and cursor.py; the JSON Schema resource is schema.py.

dataclasses.asdict(envelope) gives the JSON shape of plan 8.2 but for one rename,
which the caller does (core.Core.fetch today): Cost.cost_class is "class" in JSON
("class" is a Python keyword). Every block carries its "type" as a field, so a
block list serialises with its kind.
"""

from dataclasses import dataclass, field
from typing import Literal

# ok: a real page. partial: incomplete text kept as a fallback (a script shell, low
# coverage). blocked: a challenge page or a declined paid step. error: nothing usable.
Status = Literal["ok", "partial", "blocked", "error"]
STATUSES: tuple[Status, ...] = ("ok", "partial", "blocked", "error")

# free: no money and no remote quota. free-remote: someone else's free service.
# metered: counts against a quota. paid: costs credits.
CostClass = Literal["free", "free-remote", "metered", "paid"]


@dataclass(frozen=True)
class EngineRef:
    """Which engine produced the result, at which pin, through which chain step.

    step is a chain step (http, browser, stealth, vpn, docs, paid) or a site route as
    "route:<name>": what the corpus calls the winner.
    """

    id: str
    version: str
    generation: str
    step: str = ""


@dataclass
class Cost:
    cost_class: CostClass = "free"
    wall_s: float = 0.0
    credits: float = 0.0


@dataclass(frozen=True)
class Cursor:
    """What an opaque next_cursor names (plan 8.4); cursor.py encodes it.

    Stateless: it names the cache entry, the entry's cached_at and an offset, and
    the reader looks the entry up again. No secret key: a checksum catches a
    damaged cursor, but the caller must authorize its key before cache access.
    """

    entry: str  # Hit.ref: key plus version, never a URL, session name or cookie
    cached_at: str  # ISO time of the entry, so a refetched entry invalidates the cursor
    offset: int  # characters of the (section-filtered) body already returned
    sections: str = ""  # digest of the sections filter the offset counts in; "" for none


# ---------------------------------------------------------------- blocks


type OfferType = Literal["new", "used", "amazon_resale"]


def price_label(
    amount: str,
    offer_type: str | None,
    condition: str | None = None,
    condition_note: str | None = None,
    seller: str | None = None,
) -> str:
    label = {"new": "New", "used": "Used", "amazon_resale": "Amazon Resale"}.get(offer_type or "")
    details = ", ".join(dict.fromkeys(v for v in (label, condition, seller) if v))
    price = f"{amount} ({details})" if details else amount
    return f"{price} - {condition_note}" if condition_note else price


@dataclass(frozen=True)
class Price:
    amount: float
    currency: str  # ISO 4217
    offer_type: OfferType | None = None
    condition: str | None = None
    condition_note: str | None = None
    seller: str | None = None


@dataclass
class ProductFacts:
    price: Price | None = None
    rating: float | None = None  # the average of the ratings that customers gave
    availability: str = ""
    seller: str = ""
    delivery: str = ""
    type: Literal["product_facts"] = "product_facts"
    prices: str = ""  # whose prices, even when only this block is requested
    other_price: Price | None = None
    attributes: dict[str, str] | None = None
    specifications: dict[str, dict[str, str]] | None = None
    rating_scale: float | None = None  # the best possible rating, when the page states it
    rating_count: int | None = None
    review_rating: float | None = None  # the score of the reviewer who wrote the page
    review_rating_scale: float | None = None
    reviewer: str | None = None


OPTIONAL_OFFER_FIELDS = {
    Price: ("offer_type", "condition", "condition_note", "seller"),
    ProductFacts: (
        "other_price",
        "attributes",
        "specifications",
        "rating_scale",
        "rating_count",
        "review_rating",
        "review_rating_scale",
        "reviewer",
    ),
}


@dataclass
class VariantRow:
    options: dict[str, str] = field(default_factory=dict)
    asin: str = ""  # Amazon's id of the variant
    price: Price | None = None
    was: Price | None = None
    availability: str = ""
    sku: str = ""  # Non-Amazon variant identifier, kept as text.


@dataclass
class Variants:
    dimensions: list[str] = field(default_factory=list)
    rows: list[VariantRow] = field(default_factory=list)
    type: Literal["variants"] = "variants"
    prices: str = ""


@dataclass
class Table:
    caption: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    type: Literal["table"] = "table"


@dataclass(frozen=True)
class LinkItem:
    text: str
    href: str


@dataclass
class Links:
    items: list[LinkItem] = field(default_factory=list)
    type: Literal["links"] = "links"


@dataclass(frozen=True)
class ImageItem:
    src: str
    alt: str = ""
    ocr: str = ""


@dataclass
class Images:
    items: list[ImageItem] = field(default_factory=list)
    type: Literal["images"] = "images"


type Block = ProductFacts | Variants | Table | Links | Images
BLOCK_TYPES = ("product_facts", "variants", "table", "links", "images")


# ---------------------------------------------------------------- envelope


# Bumped on any change a reader of the JSON envelope must know about. 1: plan 8.2
# with engine.step, cached_at, expires_at, tokens_est and "<step>: <outcome>" labels.
# The JSON Schema resource (S2.4) carries the same number.
ENVELOPE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class EvidenceRecord:
    name: str
    href: str = ""
    id: str = ""
    parent_id: str = ""


@dataclass(frozen=True)
class EvidenceAlternative:
    value: str | int | bool | None
    source: str


@dataclass(frozen=True)
class ExtractedField:
    state: Literal["present", "missing", "unavailable", "conflicting"]
    sources: list[str]
    value: str | int | bool | list[EvidenceRecord] | None
    alternatives: list[EvidenceAlternative] = field(default_factory=list)


@dataclass(frozen=True)
class Extraction:
    kind: str
    confidence: str
    reasons: list[str]
    required: list[str]
    fields: dict[str, ExtractedField]


@dataclass(frozen=True)
class PayloadItem:
    id: str
    name: str
    availability: Literal["observed", "metadata_only", "linked"]
    content_type: str
    size: int | None = None


@dataclass(frozen=True)
class AvailablePayloads:
    result: str
    items: list[PayloadItem]
    omitted: int
    scan_limited: bool = False


@dataclass(frozen=True)
class PayloadProvenance:
    result: str
    id: str
    source: str
    captured_at: str
    parser: str


@dataclass(frozen=True)
class PayloadDownload:
    url: str = field(repr=False)
    filename: str
    size: int
    content_type: str
    curl: str = field(repr=False)


@dataclass
class Envelope:
    url: str
    final_url: str
    schema_version: int = ENVELOPE_SCHEMA_VERSION
    status: Status = "error"
    title: str = ""
    engine: EngineRef | None = None
    content_type: str = ""
    fetched_at: str = ""
    from_cache: bool = False
    cached_at: str | None = None
    expires_at: str | None = None
    chars: int = 0  # length of markdown as returned
    chars_total: int = 0  # before max_chars or sections cut it
    truncated: bool = False
    next_cursor: str | None = None
    tokens_est: int = 0
    cost: Cost = field(default_factory=Cost)
    # "<step>: <outcome>" or "<step>: <outcome> (<reason>)", in the order they ran.
    tiers_tried: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    markdown: str = ""
    blocks: list[Block] = field(default_factory=list)
    extraction: Extraction | None = None
    available_on_request: AvailablePayloads | None = None
    payload: PayloadProvenance | None = None
    download: PayloadDownload | None = None


@dataclass
class Results:
    """Multi-URL calls (plan 8.2)."""

    results: list[Envelope] = field(default_factory=list)
