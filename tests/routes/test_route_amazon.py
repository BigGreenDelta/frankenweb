"""The Amazon route on the recorded product pages: sessions, pacing, failures, enrich."""

import asyncio
import copy
import gzip
import tomllib
from pathlib import Path

import pytest
from routefakes import CORPUS, REPO, Replay, Store, broken_store, context

from frankenweb import chains, routes
from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.convert import Converted, html_to_markdown
from frankenweb.envelope.types import Price, ProductFacts, Variants
from frankenweb.routes import amazon
from frankenweb.routes.base import Session

URL_1D = "https://www.amazon.co.uk/dp/B0GC4RH7HT"
URL_2D = "https://www.amazon.co.uk/dp/B06XW46R2R"
PAGE_1D = gzip.decompress((CORPUS / "amazon-variants-1d" / "00.html.gz").read_bytes()).decode()
BASE = tomllib.loads((REPO / "chains.toml").read_text())
MAIN = MainContent(EngineContext("trafilatura", "2.3.1"))
COOKIES = [
    {"name": "at-acbuk", "value": "fake-1", "domain": ".amazon.co.uk", "path": "/"},
    {"name": "other", "value": "fake-2", "domain": ".example.com", "path": "/"},
]


@pytest.mark.parametrize("benefit", ["ncp", "prime"])
def test_sheet_shows_delivery_without_prime_tag(benefit: str) -> None:
    # Replay the recorded product page and exercise the old heuristic with an injected ID.
    marker = 'data-csa-c-delivery-benefit-program-id="ncp"'
    assert marker in PAGE_1D
    html = PAGE_1D.replace(marker, f'data-csa-c-delivery-benefit-program-id="{benefit}"')
    info = amazon.SessionInfo(COOKIES, True)
    page = Page()

    async def fetch_slot(slot_url: str, cookies: list[dict] | None) -> EngineReply:
        return await page.fetch(slot_url, FetchOpts(cookies=cookies))

    result = asyncio.run(
        amazon.sheet(html, URL_1D, "", fetch_slot, info, greeting=amazon.LOGGED_IN)
    )
    assert result is not None
    facts = result.blocks[0]
    assert isinstance(facts, ProductFacts)
    assert facts.delivery == "FREE delivery 21 - 30 December on your first order to UK or Ireland."
    assert facts.prices == "your own, logged in with your Amazon session."
    assert "(Prime)" not in result.markdown


@pytest.mark.parametrize(
    ("url", "target"),
    [
        (URL_1D, URL_1D),
        ("https://amazon.co.uk/Some-Name/dp/B0GC4RH7HT/ref=x?th=1", URL_1D),
        ("https://www.amazon.co.uk/gp/product/B0GC4RH7HT", URL_1D),
        ("https://www.amazon.com/dp/B0GC4RH7HT", None),
        ("https://www.amazon.co.uk/s?k=duster", None),
        ("https://notamazon.co.uk/dp/B0GC4RH7HT", None),
    ],
)
def test_target(url, target):
    assert amazon.AmazonRoute().target(url) == target


def test_product_shell():
    frame = '<div id="dp-container"></div>'
    assert amazon.product_shell(URL_1D, frame)
    assert not amazon.product_shell(URL_1D, frame + '<span id="productTitle">x</span>')
    assert not amazon.product_shell("https://www.amazon.co.uk/s?k=x", frame)
    assert not amazon.product_shell(URL_1D, PAGE_1D)


async def to_md(html: str, url: str) -> Converted:
    return html_to_markdown(html, url, MAIN, None)


def run(fetcher, url: str = URL_1D, sessions=None, session: str = ""):
    ctx = context(
        url,
        fetcher=fetcher,
        fetcher_id=fetcher.id,
        sessions=sessions,
        session=session,
        convert=to_md,
    )
    return asyncio.run(amazon.AmazonRoute().run(ctx))


class Page(Replay):
    """The 1d recording, with the product page's HTML swapped for a test's own."""

    def __init__(
        self, html: str = PAGE_1D, status: int = 200, slot_error: Exception | None = None
    ) -> None:
        super().__init__("amazon-variants-1d")
        self.html, self.status, self.slot_error = html, status, slot_error

    async def fetch(self, url, opts):
        if url == URL_1D:
            self.calls.append(url)
            self.opts.append(opts)
            st = "ok" if self.status == 200 else "not_found" if self.status == 404 else "blocked"
            return EngineReply(st, self.status, url, "text/html", html=self.html)
        if self.slot_error is not None:
            self.calls.append(url)
            raise self.slot_error
        return await super().fetch(url, opts)


def test_logged_out_sheet_without_a_session():
    http = Page()
    res = run(http)
    assert res.status == "ok" and http.unknown == []
    assert "logged out (no Amazon session on this server)" in res.markdown
    assert not res.no_cache and res.cache_variant == ""
    assert all(o.cookies is None for o in http.opts)
    # the page itself and the swatch call, nothing else
    assert len(http.calls) == 2


def test_session_cookies_go_out_on_the_login_domain_only():
    store = Store({"amazon": Session("amazon", "logged_in", COOKIES)})
    http = Page()
    res = run(http, sessions=store, session="amazon")
    assert [[c["name"] for c in o.cookies or []] for o in http.opts] == [["at-acbuk"], []]
    # the page greeted a visitor: the cookies were not accepted
    assert "logged out (the Amazon session was not accepted)" in res.markdown
    assert res.no_cache and res.cache_variant == ""
    assert "fake-1" not in repr(store.sessions) and "fake-1" not in res.markdown


def test_logged_in_page_is_cached_under_the_session_variant():
    store = Store({"amazon": Session("amazon", "logged_in", COOKIES)})
    html = PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<")
    res = run(Page(html), sessions=store, session="amazon")
    assert "- **Prices and delivery:** your own, logged in with your Amazon session" in res.markdown
    assert not res.no_cache and res.cache_variant == "session"
    assert all(
        "your own, logged in" in block.prices
        for block in res.blocks
        if isinstance(block, (ProductFacts, Variants))
    )


@pytest.mark.parametrize(
    ("store", "line"),
    [
        (
            Store({"amazon": Session("amazon", "expired", COOKIES)}),
            "logged out (the saved Amazon login has expired)",
        ),
        (
            Store({"amazon": Session("amazon", "expired", COOKIES, why="cookie ran out")}),
            "logged out (cookie ran out)",
        ),
        (
            Store({"amazon": Session("amazon", "logged_in", COOKIES[1:])}),
            "logged out (the saved session has no amazon.co.uk cookies)",
        ),
        (broken_store(), "logged out (session could not be read (store locked))"),
        (Store({"amazon": None}), "logged out (session could not be read)"),
    ],
)
def test_session_problems_are_named(store, line):
    http = Page(PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<"))
    res = run(http, sessions=store, session="amazon")
    assert line in res.markdown and res.no_cache and not res.cache_variant
    assert all(o.cookies is None for o in http.opts)


def test_expired_cookie_cannot_validate_a_greeting() -> None:
    store = Store({"amazon": Session("amazon", "logged_in", [dict(COOKIES[0], expires=1)])})
    http = Page(PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<"))
    res = run(http, sessions=store, session="amazon")
    assert all(o.cookies is None for o in http.opts)
    assert "logged out" in res.markdown and res.no_cache and not res.cache_variant


def test_price_calls_are_spaced_and_remembered(amazon_quiet, monkeypatch):
    monkeypatch.setattr(amazon, "_clock", lambda: 100.0)
    monkeypatch.setattr(amazon, "_uniform", lambda a, b: b)
    http = Replay("amazon-variants-2d")
    res = run(http, URL_2D)
    slots = [u for u in http.calls if amazon.SLOT_PATH in u]
    assert http.unknown == [] and len(slots) == 5
    assert amazon_quiet == [amazon.GAP_MAX_S] * 4
    (var,) = [b for b in res.blocks if isinstance(b, Variants)]
    assert len(var.rows) == 36 and all(r.price for r in var.rows)
    # a second sheet within the TTL asks for no price again
    again = Replay("amazon-variants-2d")
    run(again, URL_2D)
    assert [u for u in again.calls if amazon.SLOT_PATH in u] == []
    monkeypatch.setattr(amazon, "_clock", lambda: 100.0 + amazon.SLOT_TTL_S + 1)
    late = Replay("amazon-variants-2d")
    run(late, URL_2D)
    assert len([u for u in late.calls if amazon.SLOT_PATH in u]) == 5


@pytest.mark.parametrize(
    ("error", "warning"),
    [
        (RuntimeError("x"), "variant prices: price call failed (RuntimeError)"),
    ],
)
def test_failed_price_call_keeps_the_table(error, warning):
    res = run(Page(slot_error=error))
    assert res.status == "ok" and res.warnings == [warning]
    assert "| not loaded |" in res.markdown and "2 variant(s) not priced." in res.markdown
    (var,) = [b for b in res.blocks if isinstance(b, Variants)]
    assert [r.price for r in var.rows] == [None, None]


def test_price_call_status_is_reported():
    class Slot503(Page):
        async def fetch(self, url, opts):
            if amazon.SLOT_PATH in url:
                self.calls.append(url)
                return EngineReply("blocked", 503, url, "text/html", html="busy")
            return await super().fetch(url, opts)

    res = run(Slot503())
    assert res.warnings == ["variant prices: price call answered HTTP 503"]


@pytest.mark.parametrize("auth_rejected", [False, True])
def test_signed_in_price_slot_distinguishes_login_from_a_challenge(auth_rejected: bool) -> None:
    class SlotBarrier(Page):
        async def fetch(self, url, opts):
            if amazon.SLOT_PATH in url:
                assert opts.cookies
                if auth_rejected:
                    return EngineReply("ok", 302, url, redirect_to="/ap/signin")
                return EngineReply("blocked", 503, url, "text/html", html="busy")
            return await super().fetch(url, opts)

    session = Session("amazon", "logged_in", COOKIES)
    store = Store({"amazon": session})
    greeting = PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<")
    res = run(SlotBarrier(greeting), sessions=store, session="amazon")
    assert res.status == "final" and res.block and res.no_cache
    assert store.rejected == ([session] if auth_rejected else [])


@pytest.mark.parametrize("fault", ["apex", "foreign", "query", "redirect", "engine"])
def test_unverified_swatch_cannot_supply_or_cache_prices(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BadSlots(Page):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            reply = await super().fetch(url, opts)
            if amazon.SLOT_PATH in url:
                if fault == "apex":
                    reply.final_url = url.replace("www.amazon.co.uk", "amazon.co.uk")
                elif fault == "foreign":
                    reply.final_url = url.replace("www.amazon.co.uk", "other.test")
                elif fault == "query":
                    reply.final_url = url + "&other=1"
                elif fault == "redirect":
                    reply.http_status = 302
                else:
                    reply.status = "failed"
            return reply

    def unexpected_parse(text: str) -> None:
        pytest.fail("unverified swatch body reached the parser")

    monkeypatch.setattr(amazon, "parse_slots", unexpected_parse)
    host_only = [dict(COOKIES[0], domain="www.amazon.co.uk")]
    store = Store({"amazon": Session("amazon", "logged_in", host_only)})
    signed_in = fault == "apex"
    http = BadSlots(PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<"))
    res = run(http, sessions=store if signed_in else None, session="amazon")
    assert len(http.opts) == 2 and not http.opts[1].follow_redirects
    assert http.opts[1].cookies == (host_only if signed_in else None)
    assert res.status == "ok" and res.warnings and "2 variant(s) not priced" in res.markdown
    (var,) = [b for b in res.blocks if isinstance(b, Variants)]
    assert len(var.rows) == 2 and all(r.price is None and r.was is None for r in var.rows)
    assert "your own" not in var.prices and not amazon._answers


@pytest.mark.parametrize(
    ("html", "status", "result", "reason"),
    [
        ("<html></html>", 404, "final", "HTTP 404"),
        ("", 503, "blocked", "HTTP 503"),
        ("", 200, "failed", "HTTP 200"),
        (
            '<div id="dp-container"></div>' + "x" * 3000,
            200,
            "blocked",
            "a page frame without the product",
        ),
        (
            "<html><title>Amazon.co.uk</title>Click the button below to continue shopping</html>",
            200,
            "blocked",
            "a challenge page",
        ),
        ("<html><body><p>Some other page</p></body></html>", 200, "failed", "not a product page"),
    ],
)
def test_page_failures(html, status, result, reason):
    http = Page(html, status)
    res = run(http)
    assert (res.status, res.reason) == (result, reason)
    assert res.tried == (frozenset() if result == "final" else frozenset({"http"}))
    assert http.calls == [URL_1D]


# ---------------------------------------------------------------- through the runner


def runner(http, stealth):
    d = copy.deepcopy(BASE)
    d["steps"].update(http=[http.id], browser=[], stealth=[stealth.id], paid=[])
    engines = {http.id: chains.Slot(http, "free"), stealth.id: chains.Slot(stealth, "free")}
    return chains.Runner(chains.parse(d), engines, MAIN, env={}, routes=routes.load())


def test_frame_from_http_skips_http_and_stealth_page_is_enriched():
    http = Page('<div id="dp-container"></div>' + "<p>frame</p>" * 300)
    stealth = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, URL_1D, "text/html", html=PAGE_1D)
    )
    res = asyncio.run(runner(http, stealth).run(URL_1D, 5))
    assert res.tiers_tried[:3] == [
        "route:amazon-variants: blocked (a page frame without the product)",
        "http: skipped (the site route asked already)",
        "stealth: ok",
    ]
    assert res.status == "ok" and res.step == "stealth"
    assert res.markdown.startswith("## Product facts (from page markup)")
    assert "logged out (this step sends no session)" in res.markdown
    assert [type(b) for b in res.blocks[:2]] == [ProductFacts, Variants]
    assert [b.type for b in res.blocks].count("links") == 1
    assert all(b.type in ("links", "images", "table") for b in res.blocks[2:])
    assert all(
        "logged out" in b.prices for b in res.blocks if isinstance(b, (ProductFacts, Variants))
    )
    assert http.calls[0] == URL_1D and http.unknown == []
    assert stealth.opts[0].cookies is None


def test_enrich_leaves_other_pages_alone():
    route = amazon.AmazonRoute()
    ctx = context(URL_1D, fetcher=Page(), fetcher_id="http-replay")
    assert asyncio.run(route.enrich(ctx, "<html><p>other</p></html>", URL_1D)) is None
    assert asyncio.run(route.enrich(ctx, PAGE_1D, "https://www.amazon.com/dp/B0GC4RH7HT")) is None


def test_signed_in_fallback_veto_and_recovery() -> None:
    greeting = PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<")
    http = Page(greeting)
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, URL_1D, "text/html", html=greeting)
    )
    r = runner(http, browser)
    session = Session("amazon", "logged_in", COOKIES)
    store = r.sessions = Store({"amazon": session})
    first = asyncio.run(r.run(URL_1D, 5))
    assert first.cache_variant == "session" and not first.no_cache
    assert len(http.opts) == 2 and all(o.cookies for o in http.opts)
    http.status = 503
    fallback = asyncio.run(r.run(URL_1D, 5, opts=chains.RequestOpts(fresh=True)))
    assert fallback.status == "blocked" and fallback.no_cache and not fallback.cache_variant
    assert "Amazon access challenge" in repr(fallback)
    assert not browser.calls and http.opts[-1].cookies
    assert not store.rejected
    http.status = 200
    restored = asyncio.run(r.run(URL_1D, 5))
    assert restored.cache_variant == "session" and not restored.no_cache
    assert "your own, logged in" in restored.markdown and http.opts[4].cookies
    assert len(http.opts) == 5 and not browser.calls


def test_route_exception_hands_over_to_the_chain():
    class Boom(Page):
        async def fetch(self, url, opts):
            raise ValueError("boom")

    http = Boom()
    stealth = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, URL_1D, "text/html", html=PAGE_1D)
    )
    res = asyncio.run(runner(http, stealth).run(URL_1D, 5))
    assert res.tiers_tried[0] == "route:amazon-variants: error (ValueError)"
    assert res.status == "ok" and res.step == "stealth"


def test_unpriced_product_keeps_accepted_http_description() -> None:
    http = Page(
        '<html><body><div id="dp-container"><span id="productTitle">Widget</span>'
        "<article><p>Currently unavailable. "
        + "Product description words. " * 60
        + "</p></article></div></body></html>"
    )
    stealth = FakeBrowser("patchright-stealth")
    res = asyncio.run(runner(http, stealth).run(URL_1D, 5))
    assert res.status == "ok" and "Product description" in res.markdown
    assert not res.blocks and http.calls == [URL_1D] and not stealth.calls


def test_rejected_cookies_do_not_seed_logged_in_prices() -> None:
    store = Store({"amazon": Session("amazon", "logged_in", COOKIES)})
    run(Page(), sessions=store, session="amazon")
    accepted = Page(PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<"))
    run(accepted, sessions=store, session="amazon")
    assert any(amazon.SLOT_PATH in u for u in accepted.calls)


def test_lookalike_cookie_domain_is_rejected() -> None:
    assert not amazon.SITES["amazon"].keeps_cookie("at-acbuk", ".evilamazon.co.uk")


def test_max_priced_caps_swatches_even_for_large_families() -> None:
    variants = [amazon.Variant(f"{i:010}", [str(i)]) for i in range(amazon.MAX_PRICED + 10)]
    tw = amazon.Twister(variants[-1].asin, "", ["size"], variants)

    async def fetch(url: str, cookies: object) -> EngineReply:
        return EngineReply("ok", 200, url)

    asyncio.run(amazon.price_variants(URL_1D, tw, fetch))
    assert variants[-1].priced and sum(v.priced for v in variants) == amazon.MAX_PRICED


def test_amazon_apex_price_and_delivery_split() -> None:
    html = (
        '<div id="corePriceDisplay_desktop_feature_div"><span class="apex-pricetopay-value">'
        '<span aria-hidden="true">£15.00</span></span></div>'
        '<div id="deliveryBlockMessage">Free delivery Friday Details and terms</div>'
    )
    facts = amazon.product_facts.facts(html, URL_1D)
    assert facts["Price"] == "£15.00" and facts["Delivery"] == "Free delivery Friday"


@pytest.mark.parametrize(
    "destination",
    [URL_2D, "https://www.aliexpress.com/item/123456789.html", URL_1D.replace("https:", "http:")],
)
def test_different_product_never_reaches_conversion_or_swatches(destination: str) -> None:
    class Redirect(Page):
        async def fetch(self, url, opts):
            reply = await super().fetch(url, opts)
            reply.final_url = destination
            return reply

    http = Redirect()
    stealth = FakeBrowser("patchright-stealth")
    res = asyncio.run(runner(http, stealth).run(URL_1D))
    assert res.status == "error" and res.no_cache and not res.markdown and not res.blocks
    # The route fails, so the chain goes on with the next step (#127), not http again.
    assert http.calls == [URL_1D] and stealth.calls == [URL_1D]
    route = res.attempts[0]
    assert route.step == "route:amazon-variants"
    # A signed-out read's redirects are followed by the engine, so no hop count.
    assert route.reason.startswith("unexpected product destination: ")
    assert "hops" not in route.reason


@pytest.mark.parametrize(
    ("destination", "named"),
    [
        (
            "https://user:pw@www.amazon.co.uk/b/ref=x?node=secret#frag",
            "/b/ref=x",
        ),
        ("https://user:pw@www.example.com/a?t=secret", "https://www.example.com/a"),
        ("http://www.amazon.co.uk/dp/B0GC4RH7HT", "http://www.amazon.co.uk/dp/B0GC4RH7HT"),
        ("https://www.amazon.co.uk/" + "a" * 200, "/" + "a" * 119),
        ("https://www.amazon.co.uk?node=secret", "/"),
        ("https://www.amazon.co.uk/gp/x/ref=y/123-4567890-1234567?q=1", "/gp/x/ref=y/<secret>"),
        (
            "https://www.amazon.co.uk/gp/" + "a" * 104 + "/123-4567890-1234567",
            "/gp/" + "a" * 104 + "/<secret>",
        ),
    ],
)
def test_unexpected_destination_reason_names_origin_and_path_only(
    destination: str, named: str
) -> None:
    assert amazon._unexpected(destination) == f"unexpected product destination: {named}"


@pytest.mark.parametrize("renewed", [False, True])
def test_recorded_resale_offer_retains_price_condition_and_note(renewed: bool) -> None:
    html = (Path(__file__).parent / "fixtures" / "amazon-echo-resale.html").read_text()
    if renewed:
        html = html.replace("(Charcoal) </span>", "(Charcoal) (Renewed) </span>", 1)
    url = "https://www.amazon.co.uk/dp/B09B8X9RGM"
    result = asyncio.run(amazon.AmazonRoute().enrich(context(url, fetcher=Page()), html, url))
    assert result is not None
    (facts,) = result.blocks
    assert isinstance(facts, ProductFacts)
    assert facts.seller == "Amazon Resale"
    condition = "Renewed, Good" if renewed else "Good"
    note = "Minor cosmetic imperfections on the item."
    assert facts.price == Price(48.39, "GBP", "amazon_resale", condition, note)
    assert facts.other_price is None
    assert f"£48.39 (Amazon Resale, {condition}) - {note}" in result.markdown


def test_new_price_wins_when_used_offer_is_also_shown() -> None:
    html = (Path(__file__).parent / "fixtures" / "amazon-echo-resale.html").read_text()
    html = html.replace('id="usedOnlyBuybox"', 'id="used_buybox_desktop"')
    html = html.replace(
        "</body>", '<div id="buyNewSection"><span class="offer-price">£54.99</span></div></body>'
    )
    facts = amazon.product_facts.facts(html, "https://www.amazon.co.uk/dp/B09B8X9RGM")
    block = amazon.product_facts.block(facts)
    assert block.price == Price(54.99, "GBP", "new")
    assert block.seller == ""
    assert block.other_price == Price(
        48.39,
        "GBP",
        "amazon_resale",
        "Good",
        "Minor cosmetic imperfections on the item.",
        "Amazon Resale",
    )
    assert "**Other offer:** £48.39 (Amazon Resale, Good)" in amazon.product_facts.markdown(facts)


def test_unfeatured_used_price_is_separate_from_the_core_price() -> None:
    html = (Path(__file__).parent / "fixtures" / "amazon-air-duster-new.html").read_text()
    html = html.replace(
        '<a id="sellerProfileTriggerId"',
        '<div id="usedbuyBox"><div id="usedBuySection"><span class="offer-price">£11.99</span>'
        '</div><a id="sellerProfileTriggerId">Amazon Resale</a>'
        '<strong>Used: Good</strong></div><a id="sellerProfileTriggerId"',
        1,
    )
    facts = amazon.product_facts.facts(html, URL_1D)
    block = amazon.product_facts.block(facts)
    assert block.price == Price(17.19, "GBP")
    assert block.seller == "jinchane"
    assert block.other_price == Price(11.99, "GBP", "amazon_resale", "Good", seller="Amazon Resale")
    assert "**Price:** £17.19\n" in amazon.product_facts.markdown(facts)


@pytest.mark.parametrize("title", ["Widget (Renewed)", "Widget (Renewed Premium)"])
def test_renewed_offer_uses_renewed_condition(title: str) -> None:
    html = (
        f'<span id="productTitle">{title}</span><div id="desktop_qualifiedBuyBox">'
        '<span id="priceblock_ourprice">£17.19</span></div>'
    )
    facts = amazon.product_facts.facts(html, URL_1D)
    assert amazon.product_facts.block(facts).price == Price(17.19, "GBP", "used", "Renewed")
    assert "**Price:** £17.19 (Used, Renewed)" in amazon.product_facts.markdown(facts)


@pytest.mark.parametrize(
    "renewed_markup",
    [
        '<div data-buying-option-type="RENEWED">'
        '<span class="apex-pricetopay-value"><span>£34.99</span></span></div>',
        '<link itemprop="itemCondition" href="https://schema.org/RefurbishedCondition">',
    ],
)
def test_new_price_keeps_its_label_with_renewed_markup_elsewhere(renewed_markup: str) -> None:
    html = (
        '<span id="productTitle">Widget</span>'
        '<div id="corePrice_feature_div"><span class="a-offscreen">£49.99</span></div>'
        '<div data-buying-option-type="NEW">'
        '<span class="apex-pricetopay-value"><span>£49.99</span></span></div>'
        f"{renewed_markup}"
    )
    facts = amazon.product_facts.facts(html, URL_1D)
    assert amazon.product_facts.block(facts).price == Price(49.99, "GBP", "new")
    assert "**Price:** £49.99 (New)" in amazon.product_facts.markdown(facts)


def test_sheet_keeps_the_json_ld_rating_without_an_explicit_scale() -> None:
    html = (
        '<script type="application/ld+json">{"@type":"Product","name":"Lamp",'
        '"aggregateRating":{"ratingValue":4.6,"ratingCount":55}}</script>'
    )

    async def unexpected(*args: object) -> EngineReply:
        pytest.fail("No variants to fetch")

    result = asyncio.run(amazon.sheet(html, URL_1D, "", unexpected, None))
    assert result is not None and "4.6 out of 5 (55 ratings)" in result.markdown
    assert isinstance(result.blocks[0], ProductFacts) and result.blocks[0].rating == 4.6


def test_recorded_unlabelled_offer_and_variants_without_full_twister() -> None:
    html = (Path(__file__).parent / "fixtures" / "amazon-air-duster-new.html").read_text()

    async def fetch_unexpected(*args: object) -> EngineReply:
        pytest.fail("Inline swatches must work without a price request")

    result = asyncio.run(amazon.sheet(html, URL_1D, "", fetch_unexpected, None))
    assert result is not None
    facts, variants = result.blocks
    assert isinstance(facts, ProductFacts) and isinstance(variants, Variants)
    assert facts.price == Price(17.19, "GBP")
    assert facts.seller == "jinchane" and facts.other_price is None
    assert "**Price:** £17.19\n" in result.markdown
    full = amazon.twister(PAGE_1D)
    assert full is not None
    assert variants.dimensions == full.labels == ["Colour Name"]
    selected, alternate = variants.rows
    assert selected.asin == "B0GC4RH7HT" and selected.price == facts.price
    assert alternate.asin == "B0GC5536J3" and alternate.price is None
    assert "Zt7400 Violent Turbo Fan-color Box" in result.markdown
    assert "| unknown |" in result.markdown


def test_swatches_skip_an_unnamed_variant_even_with_an_inline_price() -> None:
    html = (Path(__file__).parent / "fixtures" / "amazon-air-duster-new.html").read_text()
    html = html.replace(
        '"color_name":[',
        '"color_name":[{"defaultAsin":"B000000001","dimensionValueDisplayText":" "},',
    ).replace(
        "</body>",
        '<ul id="inline-twister-row-color_name"><li data-asin="B000000001">'
        '<span class="a-price"><span class="a-offscreen">£25.00</span></span></li></ul></body>',
    )
    tw = amazon._swatch_twister(html, "B0GC4RH7HT")
    assert tw is not None
    assert [row.asin for row in tw.variants] == ["B0GC4RH7HT", "B0GC5536J3"]


def test_full_twister_skips_variants_without_dimension_values() -> None:
    html = """<script id="twister-js-init-dpx-data">
        {"dimensions":["color_name"], "variationValues":{"color_name":["Red", "Blue", null]},
        "dimensionToAsinMap":{"0":"B000000001","1":"B000000002","2":"B000000003"},
        "dimensionValuesDisplayData":{"B000000003":["  "],"B000000004":[]}}
        </script>"""
    tw = amazon.twister(html)
    assert tw is not None
    assert [row.asin for row in tw.variants] == ["B000000001", "B000000002"]


# A used-only box as recorded signed out, cut to the seller and delivery rows.
USED_BOX = (
    '<span id="productTitle">Widget</span>'
    '<div id="corePrice_feature_div"><span class="a-offscreen">£48.39</span></div>'
    '<div id="usedOnlyBuybox"><div id="usedbuyBox">'
    '<div id="deliveryBlockMessage">FREE delivery <span>Thursday, 31 December</span> . '
    "<span>Order within <span>1 hr 10 mins</span> .</span> <a>Details</a></div>"
    "<div>Sold by {seller}</div></div></div>"
)
HELP_LINK = '<a id="sellerProfileTriggerId" data-is-ubb="true">Learn more about the seller</a>'


@pytest.mark.parametrize(
    "extra",
    ["", '<div id="merchantInfoFeature_feature_div">{message}</div>'],
)
def test_help_link_is_never_the_seller(extra: str) -> None:
    message = '<span class="offer-display-feature-text-message">Learn more about the seller</span>'
    html = USED_BOX.format(seller=HELP_LINK) + extra.format(message=message)
    facts = amazon.product_facts.facts(html, URL_1D, signed_in=True)
    assert "Seller" not in facts and facts["Offer type"] == "used"
    block = amazon.product_facts.block(facts)
    assert block.seller == "" and block.price == Price(48.39, "GBP", "used")
    assert "Learn more" not in amazon.product_facts.markdown(facts)


def test_seller_name_after_a_help_link_is_found() -> None:
    name = '<a data-is-ubb="true">Example Traders</a>'
    html = USED_BOX.format(seller=HELP_LINK + name)
    facts = amazon.product_facts.facts(html, URL_1D)
    assert facts["Seller"] == "Example Traders"


@pytest.mark.parametrize("signed_in", [False, True])
def test_delivery_has_no_space_before_punctuation(signed_in: bool) -> None:
    html = USED_BOX.format(seller="")
    delivery = amazon.product_facts.facts(html, URL_1D, signed_in=signed_in)["Delivery"]
    assert delivery == "FREE delivery Thursday, 31 December. Order within 1 hr 10 mins."
    assert amazon.product_facts.delivery_text("Friday , 1 May . Over £ .50") == (
        "Friday, 1 May. Over £ .50"
    )


@pytest.mark.parametrize(
    ("markup", "seller", "offer_type"),
    [
        # A new offer from a third party.
        (
            '<div data-buying-option-type="NEW"><span class="apex-pricetopay-value">'
            '<span>£9.99</span></span></div><a id="sellerProfileTriggerId">Example Traders</a>',
            "Example Traders",
            "new",
        ),
        # "Dispatches from / Sold by".
        (
            '<div id="corePrice_feature_div"><span class="a-offscreen">£9.99</span></div>'
            '<div id="merchantInfoFeature_feature_div"><span>Sold by</span>'
            '<span class="offer-display-feature-text-message">Amazon</span></div>',
            "Amazon",
            None,
        ),
        # No offer.
        ('<span id="acrPopover" title="4.6 out of 5 stars"></span>', "", None),
    ],
)
def test_other_offers_keep_their_seller(markup: str, seller: str, offer_type: str | None) -> None:
    facts = amazon.product_facts.facts(f'<span id="productTitle">Widget</span>{markup}', URL_1D)
    block = amazon.product_facts.block(facts)
    assert block.seller == seller
    assert (block.price.offer_type if block.price else None) == offer_type
