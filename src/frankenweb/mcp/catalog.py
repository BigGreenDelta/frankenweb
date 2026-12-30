"""Tool input contracts. Validate before scheduling any work or spending."""

from typing import Any

from jsonschema import Draft202012Validator
from mcp_types import Tool

from .. import plates
from ..envelope.render import FIELD_CHOICES, PAGE_MAX, InputError, parse_options
from ..envelope.schema import SCHEMA_URI
from ..routes import plates as plate_routes
from ..routes.reddit import SORTS, TIMES

type Object = dict[str, Any]


def number(default: int, description: str) -> Object:
    return dict(type="integer", default=default, description=description)


# Existing arguments have type-only wire schemas. Runtime limits are applied
# before scheduling, including when the client skips schema validation.
TEXT = dict(type="string")
PAGE_TEXT = dict(**TEXT, minLength=1, maxLength=4096)
OPTIONAL = dict(anyOf=[TEXT, {"type": "null"}], default=None)
LIST = dict(type="array", items=TEXT)
NAMES = dict(anyOf=[LIST, {"type": "null"}], default=None)
FLAG = dict(type="boolean", default=False)
READ = dict(
    format={"enum": ["markdown", "json", ["markdown", "json"], ["json", "markdown"]]},
    fresh=FLAG,
    max_chars=dict(type="integer", minimum=1, maximum=PAGE_MAX),
    max_response_bytes=dict(type="integer", minimum=1024, maximum=PAGE_MAX),
    fields=dict(type="array", items={"enum": list(FIELD_CHOICES)}, minItems=1, maxItems=32),
    sections=dict(type="array", items=PAGE_TEXT, minItems=1, maxItems=32),
    cursor=PAGE_TEXT,
)
FETCH = dict(
    remove_links=FLAG,
    dedup_mode=dict(
        **TEXT,
        default="exact",
        description="Remove repeated Markdown paragraphs with exact, or keep them with off.",
    ),
    storage_state=dict(
        **OPTIONAL, description="Configured session name. Never send a file or cookies."
    ),
    intent=dict(
        type="object",
        additionalProperties=False,
        properties={
            "kind": {
                "enum": [
                    "resource",
                    "product",
                    "discussion",
                    "article",
                    "listing",
                    "access_barrier",
                    "unknown",
                ]
            },
            "required": {"type": "array", "items": TEXT, "maxItems": 32},
        },
        description="Page type and fields to require as direct evidence.",
    ),
)
GUIDE = (
    " Choose markdown to read, json for code or both as a list only if needed "
    f"(about double the tokens). Schema at {SCHEMA_URI}. "
    "Page with max_chars and cursor. Keep sections and content options unchanged. "
    "For a batch, continue one page with crawl and its URL. "
    "Use nonempty text up to 4096 characters and lists of at most 100 entries."
)
TOOLS: dict[str, Tool] = {}


def register(name: str, description: str, props: Object, *required: str) -> None:
    read = "format" in props
    schema: Object = dict(type="object", properties=props, additionalProperties=False)
    if required or read:
        schema["required"] = [*required, *(["format"] if read else [])]
    TOOLS[name] = Tool(
        name=name, description=description + (GUIDE if read else ""), input_schema=schema
    )


register(
    "crawl",
    "Read URLs in order. Try ?action=raw on MediaWiki, the public PMC S3 "
    "collection for open articles and E-utilities for PubMed metadata. "
    "If a result says a login expired, tell the user to run /web:login <site>. "
    "Search Gumtree by path, /uk/srpsearch+two+words, not /search?q=.",
    dict(
        **READ,
        **FETCH,
        urls=dict(**LIST, description="Supply 1 to 100 HTTP(S) URLs."),
        concurrency=number(3, "Concurrent fetches are limited to 1 to 16."),
        timeout=number(
            15,
            "Seconds each fetch step of a URL may take, at least 1. Not a wall limit: "
            "pacing and later steps add time. A document gets one deadline of this "
            "length, counted from the start of the URL.",
        ),
        wait_for=OPTIONAL,
        wait_ms=number(0, "Wait between 0 and 30000 milliseconds."),
        ocr=dict(type="boolean", default=True),
        images=FLAG,
    ),
    "urls",
)
register(
    "crawl_site",
    "Follow a site's links breadth first within the depth and page limits.",
    dict(
        **READ,
        **FETCH,
        url=TEXT,
        max_depth=number(2, "Depth is limited to 0 to 10."),
        max_pages=number(25, "Visit at least 1 page."),
        include_subdomains=FLAG,
        timeout=number(
            120,
            "Seconds for the whole crawl, at least 1. Each page also takes it as its "
            "step timeout. A cursor continuation reads one page with no crawl limit.",
        ),
    ),
    "url",
)
register(
    "read_payload",
    "Select one item from Available on request in this caller scope. "
    "A linked item may fetch content. Observed items use retained content. "
    "Binary model files return a reusable 10-minute link and curl command.",
    {k: READ[k] for k in ("format", "max_chars", "max_response_bytes")}
    | {"result": PAGE_TEXT, "id": PAGE_TEXT},
    "result",
    "id",
)
register(
    "search",
    "Find ranked pages. include_content also reads each result through the router.",
    dict(
        **READ,
        query=TEXT,
        language=dict(**TEXT, default="en"),
        time_range=OPTIONAL,
        categories=NAMES,
        engines=NAMES,
        safesearch=number(1, "Choose 0, 1 or 2."),
        pageno=number(1, "Pages start at 1. The maximum page is 100."),
        max_results=number(10, "Results are limited to 1 to 50."),
        max_retries=number(3, "Total attempts are limited to 1 to 10."),
        providers=dict(**NAMES, description="Use searxng. You.com is unavailable."),
        include_content=FLAG,
    ),
    "query",
)
register(
    "reddit_posts",
    "List a community feed or search posts by words or author. Live and in order with a "
    "saved Reddit session (/web:login reddit), else newest first from an archive. "
    "A query alone searches all of Reddit and needs that session.",
    dict(
        **READ,
        subreddit=OPTIONAL,
        sort=dict(
            **TEXT,
            default="hot",
            description="Unknown sort falls back to hot. Options include " + ", ".join(SORTS),
        ),
        time=dict(
            **TEXT,
            default="week",
            description="Unknown time falls back to week. Options include " + ", ".join(TIMES),
        ),
        limit=number(25, "Post count is limited to 1 to 100."),
        query=OPTIONAL,
        author=OPTIONAL,
    ),
)
register(
    "reddit_thread",
    "Read a Reddit post and comments by URL or id.",
    dict(
        **READ,
        post=TEXT,
        comment_limit=number(200, "Request up to 25000 comments."),
        max_depth=number(6, "Expand replies to a depth of at most 50."),
        max_comment_chars=number(1500, "Allow 1 to 20000 characters per comment."),
    ),
    "post",
)
register(
    "plate_search",
    "Search UK number plate dealers (and the DVLA when its route is loaded) for a word "
    "or initials. Returns one table merged by registration, cheapest first, with the "
    "price spread per plate. Totals include VAT and the GBP 80 DVLA fee; a price with "
    "another basis says so.",
    dict(
        **READ,
        term=dict(**TEXT, description="Letters and digits, 1 to 8, such as LEX."),
        sources=dict(
            **NAMES, description="Limit to some of: " + ", ".join(plate_routes.SOURCES) + "."
        ),
    ),
    "term",
)
register(
    "site_sessions",
    "Show session references and in-memory status. Set refresh=true after saving a login "
    "to refresh inventory. Pass site to verify just that saved login. Per-site status values: "
    "loaded (live login cookies in memory), saved (reference available, no cookies in memory), "
    "not saved (no matching item in the last inventory), failed (could not read the item during "
    "verification), expired (saved login needs renewal), unknown (no inventory yet). "
    "If a result says a login expired, tell the user to run /web:login <site>.",
    dict(refresh=FLAG, site=dict(**OPTIONAL, description="Session name to verify.")),
)
register(
    "aliexpress_fetch_log",
    "Summarise recent AliExpress reads by outcome.",
    dict(days=number(7, "Choose 1 to 90 days.")),
)
register(
    "plate_ideas",
    "Suggest UK number plates that spell seed words, with platespeak (5=S, 0=O, 13=B "
    "and similar), in each format's legal spacing. Drops letters DVLA never issues. "
    "age_fit says whether a car first registered on first_registered may carry it. "
    'In plate, "?" is one free character and "#" any number. Run search_term on DVLA '
    "and dealer plate searches. No web requests.",
    dict(
        seeds=dict(**LIST, description="1 to 10 words of 1 to 7 letters or digits."),
        first_registered=dict(
            **TEXT, description="Vehicle first registration, YYYY-MM or YYYY-MM-DD."
        ),
        initials=dict(**OPTIONAL, description="Optional 1 to 3 initials to lead the plate."),
        limit=number(50, "Candidates are limited to 1 to 200."),
    ),
    "seeds",
    "first_registered",
)
register(
    "firecrawl_local_log",
    "Summarise recent local document attempts by outcome.",
    dict(days=number(7, "Choose 1 to 90 days.")),
)


def apply_limits(name: str, args: Object) -> None:
    """Normalize legacy fallbacks before deriving cache keys or creating a job."""
    for key, value in args.items():
        if key in READ:
            continue
        if isinstance(value, list) and len(value) > 100:
            raise InputError("Too many items")
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and len(item) > 4096:
                raise InputError("Text argument too long")
            if item == "" and key not in ("dedup_mode", "sort", "time", "wait_for", "time_range"):
                raise InputError("Expected nonempty text")
    if name in ("crawl", "crawl_site"):
        if args["timeout"] < 1:
            raise InputError("Expected a positive timeout")
        if args["dedup_mode"] != "off":
            args["dedup_mode"] = "exact"
    if name == "crawl":
        if not args["urls"] or not 0 <= args["wait_ms"] <= 30000:
            raise InputError("Expected URLs and a valid page wait")
        args["concurrency"] = min(16, max(1, args["concurrency"]))
        args["wait_for"] = args["wait_for"] or None
    elif name == "crawl_site":
        if args["max_pages"] < 1:
            raise InputError("Expected a positive page count")
        args["max_depth"] = min(10, max(0, args["max_depth"]))
    elif name == "reddit_thread":
        args["comment_limit"] = min(25000, max(1, args["comment_limit"]))
        args["max_depth"] = min(50, max(1, args["max_depth"]))
        args["max_comment_chars"] = min(20000, max(1, args["max_comment_chars"]))
    elif name == "reddit_posts":
        if args["sort"] not in SORTS:
            args["sort"] = "hot"
        if args["time"] not in TIMES:
            args["time"] = "week"
        args["limit"] = min(100, max(1, args["limit"]))
    elif name == "search":
        if args["safesearch"] not in (0, 1, 2) or args["pageno"] > 100:
            raise InputError("Invalid safe search level or page")
        args["pageno"] = max(1, args["pageno"])
        args["max_results"] = min(50, max(1, args["max_results"]))
        args["max_retries"] = min(10, max(1, args["max_retries"]))
        period = (args["time_range"] or "").lower()
        args["time_range"] = period if period in ("day", "week", "month", "year") else None
        if args["providers"] is not None:
            names = {p.strip().lower() for p in args["providers"] if p.strip()}
            if names != {"searxng"}:
                raise InputError("Only SearXNG is available")
            args["providers"] = ["searxng"]
    elif name == "plate_ideas":
        if not 1 <= len(args["seeds"]) <= 10:
            raise InputError("Expected 1 to 10 seeds")
        plates.check(args["seeds"], args["first_registered"], args["initials"])
        args["limit"] = min(200, max(1, args["limit"]))
    elif name == "plate_search":
        term = plate_routes.search_term(args["term"])
        if term is None:
            raise InputError("Expected 1 to 8 letters or digits")
        args["term"] = term
        if args["sources"] is not None:
            names = {s.strip().lower() for s in args["sources"]}
            if not names or not names <= set(plate_routes.SOURCES):
                raise InputError("Unknown plate source")
            args["sources"] = [s for s in plate_routes.SOURCES if s in names]
    elif name.endswith("_log") and not 1 <= args["days"] <= 90:
        raise InputError("Expected 1 to 90 days")


def arguments(name: str, supplied: Object) -> Object:
    if name not in TOOLS:
        raise InputError("Unknown tool")
    schema = TOOLS[name].input_schema
    props = schema["properties"]
    if "format" in props:
        parse_options(supplied)
    if not Draft202012Validator(schema).is_valid(supplied) or any(
        props.get(k, {}).get("type") == "integer" and type(v) is not int
        for k, v in supplied.items()
    ):
        raise InputError("Invalid tool arguments. Check tools/list.")
    defaults = {k: v["default"] for k, v in props.items() if "default" in v}
    if name == "crawl" and any(
        field in ("blocks", "blocks.images") for field in supplied.get("fields") or ()
    ):
        defaults["images"] = True
    args = defaults | supplied
    apply_limits(name, args)
    return args
