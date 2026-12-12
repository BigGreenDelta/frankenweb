"""Tool input contracts. Validate before scheduling any work or spending."""

from typing import Any

from jsonschema import Draft202012Validator
from mcp_types import Tool

from ..envelope.render import FIELD_CHOICES, PAGE_MAX, InputError, parse_options
from ..envelope.schema import SCHEMA_URI
from ..routes.reddit import SORTS, TIMES

type Object = dict[str, Any]


def number(default: int, low: int, high: int | None = None) -> Object:
    schema: Object = dict(type="integer", minimum=low, default=default)
    if high is not None:
        schema["maximum"] = high
    return schema


def choice(default: str, choices: tuple[str, ...]) -> Object:
    return dict(type="string", enum=list(choices), default=default)


TEXT = dict(type="string", minLength=1, maxLength=4096)
OPTIONAL = dict(anyOf=[TEXT, {"type": "null"}], default=None)
LIST = dict(type="array", items=TEXT, minItems=1, maxItems=100)
NAMES = dict(anyOf=[LIST, {"type": "null"}], default=None)
FLAG = dict(type="boolean", default=False)
READ = dict(
    format={"enum": ["markdown", "json", ["markdown", "json"], ["json", "markdown"]]},
    fresh=FLAG,
    max_chars=dict(type="integer", minimum=1, maximum=PAGE_MAX),
    fields=dict(type="array", items={"enum": list(FIELD_CHOICES)}, minItems=1, maxItems=32),
    sections=dict(type="array", items=TEXT, minItems=1, maxItems=32),
    cursor=TEXT,
)
FETCH = dict(
    remove_links=FLAG,
    dedup_mode=dict(
        **choice("exact", ("exact", "off")),
        description="Remove repeated Markdown paragraphs with exact, or keep them with off.",
    ),
    storage_state=dict(
        **OPTIONAL, description="Configured session name. Never send a file or cookies."
    ),
)
GUIDE = (
    " Choose markdown to read, json for code or both as a list only if needed "
    f"(about double the tokens). Schema at {SCHEMA_URI}. "
    "Page with max_chars and cursor. Keep sections and content options unchanged. "
    "For a batch, continue one page with crawl and its URL."
)
TOOLS: dict[str, Tool] = {}


def register(name: str, description: str, props: Object, *required: str) -> None:
    read = "format" in props
    schema = dict(
        type="object",
        properties=props,
        additionalProperties=False,
        required=[*required, *(["format"] if read else [])],
    )
    TOOLS[name] = Tool(
        name=name, description=description + (GUIDE if read else ""), input_schema=schema
    )


register(
    "crawl",
    "Read URLs in order. Try ?action=raw on MediaWiki, the public PMC S3 "
    "collection for open articles and E-utilities for PubMed metadata.",
    dict(
        **READ,
        **FETCH,
        urls=LIST,
        concurrency=number(3, 1, 16),
        timeout=number(15, 1),
        wait_for=OPTIONAL,
        wait_ms=number(0, 0, 120000),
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
        max_depth=number(2, 0, 10),
        max_pages=number(25, 1),
        include_subdomains=FLAG,
        timeout=number(120, 1),
    ),
    "url",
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
        safesearch=number(1, 0, 2),
        pageno=number(1, 1, 100),
        max_results=number(10, 1, 100),
        max_retries=number(3, 0, 10),
        providers=NAMES,
        include_content=FLAG,
    ),
    "query",
)
register(
    "reddit_posts",
    "List a community feed or search the archive by words or author.",
    dict(
        **READ,
        subreddit=OPTIONAL,
        sort=choice("hot", SORTS),
        time=choice("week", TIMES),
        limit=number(25, 1, 100),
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
        comment_limit=number(200, 0, 25000),
        max_depth=number(6, 0, 50),
        max_comment_chars=number(1500, 1, 20000),
    ),
    "post",
)
register("site_sessions", "Show configured session references and in-memory status.", {})
register(
    "aliexpress_fetch_log",
    "Summarise recent AliExpress reads by outcome.",
    dict(days=number(7, 1, 365)),
)
register(
    "firecrawl_local_log",
    "Summarise recent local document attempts by outcome.",
    dict(days=number(7, 1, 365)),
)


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
    return defaults | supplied
