"""Facts a site reader found count as evidence for intent, with the reader as the source."""

import asyncio
import json
import re
import tomllib
from dataclasses import replace
from typing import Any, cast

import pytest
from routefakes import HERE, REPO, Store, context
from test_core import _core
from test_element14 import FUSE
from test_makerworld_pages import FEED, FIXTURES, Browser
from test_route_amazon import PAGE_1D, URL_1D, Page
from test_route_amazon import run as read_amazon
from test_route_amazon import runner as amazon_runner

from frankenweb import chains, routes
from frankenweb.engines.base import Captured, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.envelope.render import from_json, parse_options, to_json
from frankenweb.envelope.render import render as render_page
from frankenweb.envelope.types import Envelope, ProductFacts
from frankenweb.extraction import (
    Classification,
    Intent,
    Observation,
    ReplyRef,
    add_facts,
    assess,
)
from frankenweb.paths import Paths
from frankenweb.routes import ebay, reddit
from frankenweb.routes.base import RouteContext, RouteResult, Session
from frankenweb.secrets import TokenHolder

BASE = tomllib.loads((REPO / "chains.toml").read_text())
MODEL_FACTS = Intent("resource", ("files", "likes", "downloads"))


class Tokens(TokenHolder):
    def read(self, ref: str) -> bytes:
        return b"sample-credential"


def fetch(
    paths: Paths,
    url: str,
    intent: Intent | None,
    *,
    answers: dict[str, Any] | None = None,
    browser: Any = None,
    site_routes: dict[str, Any] | None = None,
) -> Envelope:
    """One read through Core with the repo's chains. answers: JSON by URL prefix."""

    def reply(asked: str) -> EngineReply:
        for prefix, body in (answers or {}).items():
            if asked.startswith(prefix):
                raw = json.dumps(body).encode()
                return EngineReply("ok", 200, asked, "application/json", raw=raw)
        return EngineReply("failed", 404, asked)

    class Fetcher(FakeFetcher):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            return reply(url)

    router, recorder = _core(paths, Fetcher("scrapling-http"))
    router.chains = chains.parse(BASE)
    tokens = Tokens()
    tokens.set(b"mock")
    router.routes = site_routes or routes.load(tokens)
    if browser is not None:
        router.slots[browser.id] = chains.Slot(browser, "free")
    try:
        opts = chains.RequestOpts(intent=intent)
        env, _ = asyncio.run(router.fetch_envelope(url, opts=opts))
        return env
    finally:
        recorder.close()


def values(env: Envelope, source: str) -> dict[str, Any]:
    """The found fields, each of which must name the reader."""
    assert env.extraction is not None
    found = {k: f for k, f in env.extraction.fields.items() if f.state == "present"}
    assert all(f.sources and f.sources[0].split()[0] == source for f in found.values()), found
    return {k: f.value for k, f in found.items()}


def printables(**changes: Any) -> dict[str, Any]:
    payload = json.loads((HERE / "printables-model.json").read_bytes())
    counts = dict.fromkeys(("likesCount", "downloadCount", "ratingCount"), 0)
    payload["data"]["print"].update(counts, makesCount=0, commentCount=0, **changes)
    return {"https://api.printables.com/graphql/": payload}


PRINTABLES = "https://www.printables.com/model/1618268-improved-lid"


def test_printables(paths: Paths) -> None:
    env = fetch(paths, PRINTABLES, MODEL_FACTS, answers=printables(likesCount=5))
    assert env.status == "ok" and not env.warnings
    found = values(env, "route:printables")
    assert found["likes"] == 5 and found["downloads"] == 0  # a zero count is a found value
    assert found["identity"].startswith('"Best" Remix: Improved Lid')
    assert len(found["files"]) == found["file_count"] == 13
    assert (found["files"][0].name, found["files"][0].id) == (
        "Improved Lid for Original Gasket - WPR.3mf",
        "6828925",
    )
    assert env.extraction and env.extraction.kind == "resource"
    # Both views name the reader.
    page = render_page(env, parse_options({"format": "markdown"}))
    assert "| likes | present | 5 | route:printables |" in page.texts[0]
    fields = from_json(json.loads(json.dumps(to_json(env)))).extraction
    assert fields and fields.fields["likes"].sources == ["route:printables"]


@pytest.mark.parametrize(
    ("changes", "missing"),
    [
        ({"downloadCount": None}, "downloads (missing)"),
        ({"stls": None}, "files (missing)"),
        ({"stls": [{"id": "7", "name": "a.stl"}, {"id": "8"}]}, "files (missing)"),
    ],
)
def test_printables_missing(paths: Paths, changes: dict[str, Any], missing: str) -> None:
    env = fetch(paths, PRINTABLES, MODEL_FACTS, answers=printables(**changes))
    assert env.status == "partial"
    assert f"Required evidence unresolved: {missing}" in env.warnings


def test_printables_field_the_reader_does_not_read(paths: Paths) -> None:
    intent = Intent("resource", ("collects",))
    env = fetch(paths, PRINTABLES, intent, answers=printables())
    assert env.status == "partial"
    assert env.warnings == ["Required evidence unresolved: collects (missing)"]


THING = {"id": 42, "name": "Example bracket", "like_count": 12, "download_count": 0}
FILES = [{"id": 101, "name": "bracket.stl", "size": 1024}, {"id": 102, "name": "cap.stl"}]


@pytest.mark.parametrize("gap", ["", "count", "files"])
def test_thingiverse_api(paths: Paths, gap: str) -> None:
    thing = {k: v for k, v in THING.items() if gap != "count" or k != "download_count"}
    api = "https://api.thingiverse.com/things/42"
    answers: dict[str, Any] = {} if gap == "files" else {f"{api}/files": FILES}
    if gap == "files":
        answers[f"{api}/files"] = {"error": "unavailable"}
    answers[api] = thing
    env = fetch(paths, "https://www.thingiverse.com/thing:42", MODEL_FACTS, answers=answers)
    found = values(env, "route:thingiverse")
    assert found["identity"] == "Example bracket" and found["likes"] == 12
    if not gap:
        assert env.status == "ok" and not env.warnings
        assert found["downloads"] == 0 and [f.name for f in found["files"]] == [
            "bracket.stl",
            "cap.stl",
        ]
        return
    missing = "downloads" if gap == "count" else "files"
    assert env.status == "partial" and missing not in found
    assert f"Required evidence unresolved: {missing} (missing)" in env.warnings


@pytest.mark.parametrize(("published", "unreadable"), [(None, 2), (9, 0), (9, 2)])
def test_thingiverse_cut_file_list(paths: Paths, published: int | None, unreadable: int) -> None:
    """A list with rows missing is not the files, and its length is not the count."""
    api = "https://api.thingiverse.com/things/42"
    rows = [*FILES[:1], *[{"id": 7}] * unreadable] if unreadable else FILES
    count = {} if published is None else {"file_count": published}
    answers = {f"{api}/files": rows, api: THING | count}
    intent = Intent("resource", ("files", "file_count"))
    env = fetch(paths, "https://www.thingiverse.com/thing:42", intent, answers=answers)
    found = values(env, "route:thingiverse")
    assert env.status == "partial" and "bracket.stl" in env.markdown
    assert "files" not in found and found.get("file_count") == published


def test_makerworld(paths: Paths) -> None:
    props = json.loads((FIXTURES / "model.json").read_text())
    props["design"].update(likeCount=0, collectionCount=9, downloadCount=584, license="BY-NC")
    feed = Captured(FEED, 200, "application/json", (FIXTURES / "reviews.json").read_bytes())

    def read(*required: Any) -> Envelope:
        url = "https://makerworld.com/en/models/123-test-clamp"
        return fetch(paths, url, Intent(None, required), browser=Browser(props, [feed]))

    env = read("identity", "likes", "collects", "downloads", "licence")
    assert env.status == "ok" and not env.warnings
    assert values(env, "route:makerworld-download") == {
        "identity": "Test clamp",
        "likes": 0,
        "collects": 9,
        "downloads": 584,
        "licence": "BY-NC",
    }
    env = read("likes", "files")
    assert env.status == "partial"
    assert env.warnings == ["Required evidence unresolved: files (missing)"]


def test_element14_product(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")
    url = "https://uk.farnell.com/dp/1360825"

    def read(*required: Any, **changes: Any) -> Envelope:
        result = {"numberOfResults": 1, "products": [FUSE | changes]}
        answers = {"https://api.element14.com/": {"premierFarnellPartNumberReturn": result}}
        return fetch(paths, url, Intent("product", required), answers=answers)

    env = read()
    assert env.status == "ok" and not env.warnings
    assert values(env, "route:element14") == {
        "identity": "SCHURTER ceramic fuse",
        "variant": "1360825",
        "price": "0.78",
        "currency": "GBP",
    }
    env = read("delivery")
    assert env.status == "partial"
    assert env.warnings == ["Required evidence unresolved: delivery (missing)"]
    env = read(prices=[])
    assert env.status == "partial" and "price" not in values(env, "route:element14")


def test_autotrader_product_block(paths: Paths) -> None:
    ident = "202612098598614"
    url = f"https://www.autotrader.co.uk/car-details/{ident}"
    html = (HERE / "autotrader" / f"{ident}.html").read_text()
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("ok", 200, url, html=html))
    intent = Intent(None, ("identity", "price", "currency", "seller", "delivery"))
    env = fetch(paths, url, intent, browser=browser)
    found = values(env, "route:autotrader-car-details")
    assert found["price"] == "12500.00" and found["currency"] == "GBP"
    assert found["seller"] == "Rowlands Motor Company" and found["identity"]
    assert env.status == "partial"
    assert env.warnings == ["Required evidence unresolved: delivery (missing)"]


SEARCH = "https://makerworld.com/en/search/models?keyword=clamp"


@pytest.mark.parametrize(
    "props", [json.loads((FIXTURES / "search.json").read_text()), {"designs": [], "total": 0}]
)
def test_listing(paths: Paths, props: dict[str, Any]) -> None:
    env = fetch(paths, SEARCH, Intent("listing", ("total",)), browser=Browser(props, []))
    found = values(env, "route:makerworld-download")
    assert env.status == "ok" and found["total"] == props["total"]
    assert [(e.name, e.href) for e in found["entries"]] == [
        ("Test clamp", "https://makerworld.com/en/models/123") for _ in props["designs"]
    ]


class Fixed:
    """A route that gives back one result."""

    name = "printables"
    needs: frozenset[Any] = frozenset()

    def __init__(self, result: RouteResult) -> None:
        self.result = result

    def target(self, url: str) -> str:
        return url

    async def run(self, ctx: RouteContext) -> RouteResult:
        return self.result


def fixed(paths: Paths, result: RouteResult, intent: Intent | None) -> Envelope:
    return fetch(paths, PRINTABLES, intent, site_routes={"printables": Fixed(result)})


FULL = RouteResult(
    "ok",
    "scrapling-http",
    "Model",
    "Model text",
    evidence={"likes": [Observation(3, "api/likes")]},
)


def test_partial_and_blocked_reads_keep_their_status(paths: Paths) -> None:
    likes = Intent(None, ("likes",))
    assert fixed(paths, FULL, likes).status == "ok"
    env = fixed(paths, replace(FULL, status="partial", warnings=["cut short"]), likes)
    assert env.status == "partial" and env.warnings == ["cut short"]
    env = fixed(paths, replace(FULL, status="final", block=True), likes)
    assert env.status == "blocked" and env.extraction is None


def test_source_keeps_the_reader_detail(paths: Paths) -> None:
    env = fixed(paths, FULL, Intent(None, ("likes",)))
    assert env.extraction
    assert env.extraction.fields["likes"].sources == ["route:printables api/likes"]


def test_facts_never_add_requirements(paths: Paths) -> None:
    result = replace(FULL, evidence={}, blocks=[ProductFacts(seller="Shop")])
    env = fixed(paths, result, Intent(None, ("seller",)))
    assert env.status == "ok" and env.extraction
    assert env.extraction.kind == "product" and env.extraction.required == ["seller"]


def test_read_without_intent_has_no_evidence(paths: Paths) -> None:
    env = fixed(paths, FULL, None)
    assert env.status == "ok" and env.extraction is None and env.markdown == "Model text"


COOKIE: Any = {
    "name": "sample",
    "value": "value",
    "domain": ".ebay.com",
    "path": "/",
    "secure": True,
}


LISTING = (REPO / "tests/fixtures/ebay/listing.html").read_text()
EBAY = "https://www.ebay.com/itm/123456789012"


def ld_json(price: str | None, currency: str | None = "USD") -> str:
    given = {"price": price, "priceCurrency": currency}
    offer = {"@type": "Offer"} | {key: value for key, value in given.items() if value}
    product = {"@type": "Product", "name": "Graphics card", "sku": "GC-1", "offers": offer}
    return f'<script type="application/ld+json">{json.dumps(product)}</script>'


def read_ebay(
    url: str, html: str, intent: Intent | None, *, signed_in: bool = True
) -> chains.ChainResult:
    """One read of a listing URL that ends on EBAY: by the route's signed-in browser,
    or, without a session, by the http step of the normal chain."""
    reply = EngineReply("ok", 200, EBAY, "text/html", html=html)
    engine = (
        FakeBrowser("patchright-stealth", reply=reply)
        if signed_in
        else FakeFetcher("scrapling-http", reply=reply)
    )
    store: Any = Store({"ebay": Session("ebay", "logged_in", [COOKIE])})
    runner = chains.Runner(
        chains.parse(BASE),
        {engine.id: chains.Slot(engine, "free")},
        None,
        env={},
        routes=routes.load(),
        sessions=store if signed_in else None,
    )
    return asyncio.run(runner.run(url, opts=chains.RequestOpts(intent=intent)))


@pytest.mark.parametrize("signed_in", [True, False])
@pytest.mark.parametrize("ld_price", ["129.95", "129.950"])
def test_ebay_listing_page(ld_price: str, signed_in: bool) -> None:
    """The facts join the page's own evidence, and an equal JSON-LD price does not conflict."""
    intent = Intent("product", ("seller", "delivery", "rating"))
    result = read_ebay(EBAY, LISTING + ld_json(ld_price), intent, signed_in=signed_in)
    assert result.step == ("route:ebay" if signed_in else "http") and result.extraction
    fields = result.extraction.fields
    assert fields["price"].value in {"129.95", ld_price} and fields["currency"].value == "USD"
    assert fields["seller"].value == "Example Parts Shop"
    assert fields["seller"].observations[0].source == "route:ebay"
    assert fields["delivery"].value == "US $8.00 shipping"
    assert result.status == "partial"
    assert result.warnings[-1] == "Required evidence unresolved: rating (missing)"
    assert sum("unresolved" in note for note in result.warnings) == 1


def test_ebay_listing_read_by_the_chain_resolves() -> None:
    intent = Intent(None, ("identity", "price", "currency", "seller"))
    result = read_ebay(EBAY, LISTING, intent, signed_in=False)
    assert result.step == "http" and result.extraction
    assert result.status == "ok" and not result.extraction.gaps
    assert not any("ecovery" in note or "unresolved" in note for note in result.warnings)
    plain = read_ebay(EBAY, LISTING, None, signed_in=False)
    assert plain.status == "ok" and plain.markdown == result.markdown


@pytest.mark.parametrize("signed_in", [True, False])
def test_ebay_redirect_to_another_listing(signed_in: bool) -> None:
    url = "https://www.ebay.com/itm/999999999999"
    intent = Intent(None, ("price", "seller"))
    result = read_ebay(url, LISTING, intent, signed_in=signed_in)
    assert result.status == "partial" and result.extraction
    assert result.extraction.gaps == ("price", "seller")
    assert result.markdown.startswith("# Graphics card")
    if signed_in:
        html = LISTING + ld_json("129.95")
        result = read_ebay(url, html, Intent("product"))
        assert result.status == "partial" and result.extraction
        assert result.extraction.gaps == ("identity", "variant", "price", "currency")
        assert read_ebay(url, html, None).status == "ok"


@pytest.mark.parametrize(
    ("price", "currency", "gap"),
    [(None, "GBP", "price"), ("99.00", None, "currency")],
)
def test_half_an_offer_is_not_joined_with_the_reader(
    price: str | None, currency: str | None, gap: str
) -> None:
    """The page shows US $129.95. Its half offer and the other half of the reader's
    price would make a price that is not on the page."""
    intent = Intent(None, ("identity", "price", "currency", "seller"))
    html = LISTING + ld_json(price, currency)
    result = read_ebay(EBAY, html, intent, signed_in=False)
    assert result.status == "partial" and result.extraction
    assert result.extraction.gaps == (gap,)


ASIN = "B0GC4RH7HT"


def test_amazon_page_read_by_the_chain() -> None:
    frame = Page('<div id="dp-container"></div>' + "<p>frame</p>" * 300)

    def read(intent: Intent) -> chains.ChainResult:
        reply = EngineReply("ok", 200, URL_1D, "text/html", html=PAGE_1D)
        stealth = FakeBrowser("patchright-stealth", reply=reply)
        opts = chains.RequestOpts(intent=intent)
        return asyncio.run(amazon_runner(frame, stealth).run(URL_1D, 5, opts=opts))

    result = read(Intent("product"))
    assert result.step == "stealth" and result.extraction
    fields = result.extraction.fields
    assert fields["variant"].value == ASIN and fields["price"].value
    assert fields["price"].observations[-1].source == "route:amazon-variants"
    # The page has several top headings. The reader's title says which one is the product.
    assert str(fields["identity"].value).startswith("Air Duster")
    assert result.status == "ok" and not result.extraction.gaps
    assert not any("ecovery" in note or "unresolved" in note for note in result.warnings)
    result = read(Intent("product", ("files",)))
    assert result.status == "partial"
    assert result.warnings[-2:] == [
        chains.NO_RECOVERY,
        "Required evidence unresolved: files (missing)",
    ]


def test_amazon_variant_is_the_one_on_the_page() -> None:
    assert read_amazon(Page()).evidence["variant"][0].value == ASIN
    # The page shows another member of the family, with that one's price.
    other = next(a for a in re.findall(r'"(B0[A-Z0-9]{8})"', PAGE_1D) if a != ASIN)
    html, count = re.subn(r'("currentAsin"\s*:\s*)"[^"]+"', rf'\1"{other}"', PAGE_1D)
    assert count
    assert read_amazon(Page(html)).evidence["variant"][0].value == other
    # An accepted page without product data proves no variant.
    text = "<p>" + "Product description words. " * 60 + "</p>"
    result = read_amazon(Page(f"<html><body><article>{text}</article></body></html>"))
    assert result.status == "ok" and "variant" not in result.evidence


@pytest.mark.parametrize(
    ("sources", "name", "state"),
    [
        (("html:/h1[1]", "html:/h1[2]"), "Card", "present"),
        (("html:/h1[1]", "html:/h1[2]"), "Other", "conflicting"),
        (("html:/h1[1]", "json-ld:name"), "Card", "conflicting"),
    ],
)
def test_reader_title_settles_only_headings(
    sources: tuple[str, str], name: str, state: str
) -> None:
    seen = [Observation(v, s) for v, s in zip(("Card", "About"), sources, strict=True)]
    page = Classification("product", "low", ())
    report = assess(page, Intent("product"), {"identity": seen})
    joined = add_facts(report, {"identity": [Observation(name, "route:x")]})
    assert joined.fields["identity"].state == state


@pytest.mark.parametrize("var", ["0", "00", "12"])
def test_ebay_variation_zero_is_no_variation(var: str) -> None:
    asked: list[str] = []

    class Api:
        async def run(self, ctx: Any, item_id: str, search: Any, variation: str) -> RouteResult:
            asked.append(variation)
            return RouteResult("ok")

    route = ebay.EbayRoute()
    route._api = cast(Any, Api())
    asyncio.run(route.run(context(f"{EBAY}?var={var}")))
    assert asked == ["12" if var == "12" else ""]


@pytest.mark.parametrize(
    ("text", "price", "currency"),
    [
        ("US $1,129.95", "1129.95", "USD"),
        ("£5.00/ea", "5.00", "GBP"),
        ("C $20.00", None, None),
        ("US $5.00 to US $9.00", None, None),
    ],
)
def test_ebay_price_text(text: str, price: str | None, currency: str | None) -> None:
    found = ebay._facts(
        f'<h1 class="x-item-title__mainTitle">Card</h1><p class="x-price-primary">{text}'
    )
    assert [found[k][0].value if k in found else None for k in ("price", "currency")] == [
        price,
        currency,
    ]


def test_reddit_thread_and_replies() -> None:
    comments = [
        reddit.Comment(
            "a",
            1,
            "Hi",
            None,
            0,
            id="t1_b",
            replies=[reddit.Comment("c", 1, "Yo", None, 1, id="t1_d")],
        )
    ]
    post = {"id": "abc", "title": "Question", "score": 0, "num_comments": 5}
    found = reddit._thread_facts(post, comments)
    assert found["root_post"][0].value == "t3_abc" and found["votes"][0].value == 0
    assert found["replies"][0].value == (ReplyRef("t1_b", "t3_abc"), ReplyRef("t1_d", "t1_b"))
    # Reddit counts five comments, and none were read.
    assert "replies" not in reddit._thread_facts(post, [])
    assert reddit._thread_facts(post | {"num_comments": 0}, [])["replies"][0].value == ()
