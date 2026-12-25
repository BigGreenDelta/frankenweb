"""The AliExpress route on recorded item data answers (fork fixtures, commit c6a21f4).

The fixtures hold the pdp API answer and the description HTML of three items. Item
1005012556272268 was recorded logged out: its sale price is a new-shopper welcome deal
(GBP 4.89 against a regular GBP 12.04), which a logged-out sheet must never show.
"""

import asyncio
import json
import time
from dataclasses import replace
from urllib.parse import quote

import pytest
from routefakes import HERE, Store, broken_store, context

from frankenweb import chains, routes
from frankenweb.engines.base import Captured, EngineReply, ParseOpts
from frankenweb.engines.fakes import FakeBrowser, FakeDocParser, FakeFetcher
from frankenweb.envelope.types import Images, ProductFacts, Table, Variants
from frankenweb.routes import aliexpress as ae
from frankenweb.routes import ocr
from frankenweb.routes.base import Session, SessionError, SessionUnreadable
from frankenweb.sessions import SessionUnknown

FIX = HERE / "aliexpress"
A, B, WELCOME = "1005003561184819", "1005013417484054", "1005012556272268"
COOKIES = [
    {"name": "_hvn_login", "value": "fake-login", "domain": ".aliexpress.com", "path": "/"},
    {
        "name": "aep_usuc_f",
        "value": "site=glo&c_tp=EUR&region=DE",
        "domain": ".aliexpress.com",
        "path": "/",
    },
]


def recorded(pid: str) -> dict:
    return json.loads((FIX / f"ae-{pid}.json").read_text())


def url(pid: str) -> str:
    return f"https://www.aliexpress.com/item/{pid}.html"


def pdp_capture(pid: str, currency: str = "GBP", body: bytes | None = None) -> Captured:
    data = quote(
        json.dumps({"productId": pid, "country": "UK", "_currency": currency, "_lang": "en_US"})
    )
    api = f"https://acs.aliexpress.com/h5/{ae.PDP_API}/1.0/?jsv=2.5.1&data={data}"
    if body is None:
        body = ("mtopjsonp1(" + json.dumps(recorded(pid)["pdp"]) + ")").encode()
    return Captured(api, 200, "application/javascript", body)


@pytest.mark.parametrize(
    ("link", "pid"),
    [
        (f"https://www.aliexpress.com/item/{A}.html?spm=a2g0o&gatewayAdapt=glo2usa", A),
        (f"https://de.aliexpress.com/item/{A}.html", A),
        (f"https://m.aliexpress.us/item/{A}.html", A),
        ("https://www.aliexpress.com/item/123.html", None),
        (f"https://evil-aliexpress.com/item/{A}.html", None),
        (f"https://www.aliexpress.com/store/{A}.html", None),
    ],
)
def test_item_id(link, pid):
    assert ae.item_id(link) == pid
    assert ae.AliExpressRoute().target(link) == (url(pid) if pid else None)


def test_mtop_answers():
    punish = ae.parse_mtop((FIX / "punish.jsonp").read_text())
    assert ae.blocked_reason(punish) == (
        f"{ae.BLOCKED} (slider CAPTCHA on the item data request, FAIL_SYS_USER_VALIDATE)"
    )
    assert ae.pdp_result(punish) is None
    good = ae.parse_mtop("mtopjsonp3(" + json.dumps(recorded(A)["pdp"]) + ");")
    assert ae.blocked_reason(good) is None and "SKU" in (ae.pdp_result(good) or {})
    assert ae.parse_mtop("not json") is None and ae.parse_mtop("[1]") is None


def test_item_data():
    item = ae.item_data(ae.pdp_result(recorded(A)["pdp"]) or {}, A)
    assert item["id"] == A and item["title"]
    assert len(item["variants"]) == 7
    assert {v["currency"] for v in item["variants"]} == {"GBP"}
    first = item["variants"][0]
    assert first["price"] == 160.49 and first["sale_price"] == 128.39 and first["sku_id"]
    assert item["specs"] and item["shipping"][0]["method"]
    assert item["desc_url"].startswith("https://") and "token=REDACTED" in item["desc_url"]


def test_shown_price_never_gives_logged_out_visitors_the_sale_price():
    p = {"price": 12.04, "sale_price": 4.89, "currency": "GBP"}
    assert ae.shown_price(p, logged_in=False) == (12.04, None)
    assert ae.shown_price(p, logged_in=True) == (4.89, 12.04)
    assert ae.shown_price({"price": 5.0, "sale_price": 5.0}, True) == (5.0, None)
    assert ae.shown_price({"price": None, "sale_price": 3.0}, True) == (3.0, None)
    assert ae.shown_price({"price": None, "sale_price": 3.0}, False) == (None, None)


def sheet(pid: str, state: str, why: str = "") -> tuple[str, list]:
    item = ae.item_data(ae.pdp_result(recorded(pid)["pdp"]) or {}, pid)
    md = ae.item_markdown(item, url(pid), "", "", state, why)
    return md, ae.item_blocks(item, state == ae.LOGGED_IN, [], {})


def all_prices(blocks: list) -> list[float]:
    out = []
    for b in blocks:
        if isinstance(b, ProductFacts) and b.price:
            out.append(b.price.amount)
        if isinstance(b, Variants):
            out += [p.amount for r in b.rows for p in (r.price, r.was) if p]
    return out


@pytest.mark.parametrize("state", [ae.NO_SESSION, ae.EXPIRED, ae.SESSION_ERROR])
def test_logged_out_sheets_carry_regular_prices_only(state):
    md, blocks = sheet(WELCOME, state)
    assert "£12.04" in md and "4.89" not in md
    assert 4.89 not in all_prices(blocks) and 12.04 in all_prices(blocks)
    assert "regular prices only" in md and "new-shopper" in md
    assert "Your price" not in md


def test_logged_in_sheet_shows_the_owners_price():
    md, blocks = sheet(A, ae.LOGGED_IN)
    assert md.splitlines()[2].startswith("- **Prices:** your own, logged in")
    assert "| Your price (logged in) | Was |" in md and "£128.39" in md
    (var,) = [b for b in blocks if isinstance(b, Variants)]
    assert var.rows[0].price.amount == 128.39 and var.rows[0].was.amount == 160.49
    assert var.rows[0].sku == "12000026291225059"
    assert len({row.sku for row in var.rows if row.sku}) == 7
    assert not any(isinstance(b, Table) and b.caption == "SKU ids" for b in blocks)
    assert any(isinstance(b, Table) and b.caption == "Specifications" for b in blocks)


def test_single_sku_without_options_stays_in_the_variants_block() -> None:
    item = ae.item_data(ae.pdp_result(recorded(A)["pdp"]) or {}, A)
    item["variants"] = item["variants"][:1]
    item["option_groups"] = []
    item["variants"][0]["options"] = {}
    blocks = ae.item_blocks(item, False, [], {})
    (var,) = [b for b in blocks if isinstance(b, Variants)]
    assert var.dimensions == [] and var.rows[0].sku == "12000026291225059"
    assert var.rows[0].price and var.rows[0].price.amount == 160.49


def test_logged_out_variants_table():
    md, blocks = sheet(A, ae.NO_SESSION)
    assert "Price (regular)" in md and "| Was |" not in md and "128.39" not in md
    (var,) = [b for b in blocks if isinstance(b, Variants)]
    assert len(var.rows) == 7 and {r.price.amount for r in var.rows if r.price} >= {160.49}
    assert all(r.was is None for r in var.rows)


@pytest.mark.parametrize(
    ("state", "why", "text"),
    [
        (
            ae.EXPIRED,
            "cookie ran out",
            "your AliExpress session has expired or was not accepted (cookie ran out)",
        ),
        (
            ae.SESSION_ERROR,
            "store locked",
            "the AliExpress session could not be read (store locked)",
        ),
        (ae.NO_SESSION, "", "logged out (no AliExpress session on this server)"),
    ],
)
def test_session_lines(state, why, text):
    assert text in ae.session_line(state, why)
    assert ae.session_line(None) == ""


# ---------------------------------------------------------------- the route


class Page:
    """The Playwright Page bits the route's action touches."""

    def __init__(self, after: list[dict]) -> None:
        self.context = self
        self.after = after

    async def cookies(self) -> list[dict]:
        return self.after


class Browser(FakeBrowser):
    def __init__(self, *replies: EngineReply | Exception, after: list[dict] | None = None) -> None:
        super().__init__("patchright-stealth", page=Page(COOKIES if after is None else after))
        self.replies = list(replies)

    async def run_page(self, url, opts, action=None):
        self.calls.append(url)
        self.opts.append(opts)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if action is not None:
            await action(self.page)
        return reply


def page(
    *captured: Captured, html: str = "<html></html>", final: str = "", status: int = 200
) -> EngineReply:
    return EngineReply(
        "ok", status, final or url(A), "text/html", html=html, captured=list(captured)
    )


PNG = b"\x89PNG\r\n\x1a\nfake"


class Desc(FakeFetcher):
    """Answers the description URL from the fixture and image URLs with PNG bytes."""

    def __init__(self, pid: str, fail: bool = False) -> None:
        super().__init__("http")
        self.pid, self.fail = pid, fail

    async def fetch(self, url, opts):
        link = url
        self.calls.append(link)
        self.opts.append(opts)
        if self.fail:
            return EngineReply("failed", 500, link)
        if "desc.htm" in link:
            return EngineReply(
                "ok", 200, link, "text/html", raw=recorded(self.pid)["desc"].encode()
            )
        return EngineReply("ok", 200, link, "image/png", raw=PNG)


class OcrParser(FakeDocParser):
    caps = frozenset({"ocr"})


def run(
    browser,
    pid: str = A,
    store=None,
    ocr_on: bool = False,
    parser=None,
    fetcher=None,
    session: str = "aliexpress",
):
    ctx = context(
        url(pid),
        browser=browser,
        browser_id=browser.id,
        fetcher=fetcher or Desc(pid),
        fetcher_id="http",
        ocr=parser,
        ocr_id="rapidocr" if parser else "",
        sessions=store,
        session=session if store else "",
        opts=chains.RequestOpts(ocr=ocr_on),
    )
    route = ae.AliExpressRoute(
        limits=ocr.Limits(max_images=60, max_bytes=1000, budget_s=30, downloads=4)
    )
    return asyncio.run(route.run(ctx))


def test_logged_out_load():
    br = Browser(page(pdp_capture(A)))
    res = run(br)
    assert res.status == "ok" and res.engine_id == "patchright-stealth"
    assert "logged out (no AliExpress session on this server)" in res.markdown
    assert "guest prices" in res.markdown and "new-shopper" in res.markdown
    assert not res.no_cache and res.cache_variant == "" and res.warnings == []
    assert 160.49 in all_prices(res.blocks) and 128.39 not in all_prices(res.blocks)
    opts = br.opts[0]
    assert [c["name"] for c in opts.cookies or []] == ["aep_usuc_f", "intl_locale"]
    assert opts.capture_any and opts.capture_ms == ae.PDP_WAIT_MS
    assert opts.skip_resources == ae.SKIP_RESOURCES
    assert [m.url_contains for m in opts.capture] == [ae.PDP_API, ae.PUNISH]
    assert "## Description" in res.markdown and "OCR: off for this crawl" in res.markdown


def test_stable_session_shows_recorded_prices_and_keeps_the_users_region_cookie():
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    br = Browser(page(pdp_capture(A)))
    res = run(br, store=store)
    assert res.status == "ok" and res.cache_variant == "session" and not res.no_cache
    assert "your own, logged in" in res.markdown and "£128.39" in res.markdown
    assert {128.39, 160.49} <= set(all_prices(res.blocks))
    sent = {c["name"]: c["value"] for c in br.opts[0].cookies or []}
    assert sent["aep_usuc_f"] == COOKIES[1]["value"] and sent["intl_locale"] == "en_US"
    assert store.checked == [COOKIES, COOKIES] and len(br.calls) == 1
    assert "fake-login" not in res.markdown and "fake-login" not in " ".join(res.warnings)


@pytest.mark.parametrize(
    "cookie, before, after",
    [
        ("_hvn_login", "account-a", "account-b"),
        ("xman_us_t", "x_lid=account-a", "x_lid=account-b"),
    ],
)
def test_account_change_makes_the_price_unknown(cookie: str, before: str, after: str) -> None:
    initial = [dict(COOKIES[0], name=cookie, value=before)]
    remaining = [dict(initial[0], value=after)]
    store = Store({"aliexpress": Session("aliexpress", "logged_in", initial)})
    res = run(Browser(page(pdp_capture(A)), after=remaining), store=store)
    assert "attribution unknown" in res.markdown and res.no_cache and not res.cache_variant
    assert "your own" not in res.markdown and "£128.39" not in res.markdown
    assert 128.39 not in all_prices(res.blocks)


def test_price_missing_from_the_session_response_stays_unknown() -> None:
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    answer = recorded(A)["pdp"]
    price = answer["data"]["result"]["PRICE"]
    del price["targetSkuPriceInfo"], price["skuIdStrPriceInfoMap"]
    capture = pdp_capture(A, body=json.dumps(answer).encode())
    res = run(Browser(page(capture)), store=store)
    assert res.status == "ok"
    assert "attribution unknown" in res.markdown and res.no_cache
    assert "your own" not in res.markdown
    for block in res.blocks:
        if isinstance(block, (ProductFacts, Variants)):
            assert "attribution unknown" in block.prices
    assert not all_prices(res.blocks)


def test_session_scope_before_and_after_loading_the_item() -> None:
    other = [dict(COOKIES[0], domain=d) for d in ("notaliexpress.com", ".aliexpress.us")]
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES + other)})
    br = Browser(page(pdp_capture(WELCOME), final=url(WELCOME)), after=other)
    res = run(br, pid=WELCOME, store=store)
    assert {c["domain"] for c in br.opts[0].cookies or []} == {".aliexpress.com"}
    assert not store.checked and res.no_cache and res.cache_variant == ""
    assert 4.89 not in all_prices(res.blocks) and "4.89" not in res.markdown


def test_session_store_can_withhold_cookies_for_this_url() -> None:
    expected = url(WELCOME)

    class Denied(Store):
        def cookies_for(self, session: Session, url: str) -> None:
            assert url == expected

    store = Denied({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    br = Browser(page(pdp_capture(WELCOME), final=url(WELCOME)))
    res = run(br, pid=WELCOME, store=store)
    assert [c["name"] for c in br.opts[0].cookies or []] == ["aep_usuc_f", "intl_locale"]
    assert res.no_cache and "4.89" not in res.markdown


def test_store_rejects_stable_session_with_unknown_attribution_and_login_hint():
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)}, login=False)
    res = run(Browser(page(pdp_capture(WELCOME), final=url(WELCOME))), pid=WELCOME, store=store)
    assert "attribution unknown" in res.markdown
    assert "the stored AliExpress session was not accepted" in res.markdown
    assert "Log in again with site-login" in res.markdown
    for block in res.blocks:
        if isinstance(block, (ProductFacts, Variants)):
            assert "attribution unknown" in block.prices and "regular prices only" in block.prices
    assert "4.89" not in res.markdown and res.no_cache and res.cache_variant == ""


def test_expired_session_is_not_sent():
    store = Store(
        {"aliexpress": Session("aliexpress", "expired", COOKIES, why="login cookie gone")}
    )
    br = Browser(page(pdp_capture(A)))
    res = run(br, store=store)
    assert [c["name"] for c in br.opts[0].cookies or []] == ["aep_usuc_f", "intl_locale"]
    assert "(login cookie gone)" in res.markdown and res.no_cache and store.checked == []
    assert "attribution unknown" in res.markdown and "Log in again with site-login" in res.markdown


@pytest.mark.parametrize("remaining", [[], [dict(COOKIES[0], expires=1)]])
def test_missing_or_expired_cookie_during_load_suppresses_welcome_deal(
    remaining: list[dict],
) -> None:
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    br = Browser(page(pdp_capture(WELCOME), final=url(WELCOME)), after=remaining)
    res = run(br, pid=WELCOME, store=store)
    assert res.no_cache and not res.cache_variant and "expired" in res.markdown
    assert "attribution unknown" in res.markdown and "Log in again with site-login" in res.markdown
    assert "4.89" not in res.markdown and 4.89 not in all_prices(res.blocks)


def test_unreadable_session_loads_logged_out():
    br = Browser(page(pdp_capture(A)))
    res = run(br, store=broken_store())
    assert "could not be read (store locked)" in res.markdown and res.no_cache


def test_browser_error_on_the_session_load_is_final():
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    br = Browser(RuntimeError("boom with fake-login"), page(pdp_capture(A)))
    res = run(br, store=store)
    assert len(br.calls) == 1 and res.status == "final" and res.no_cache
    assert res.reason == "the logged-in page load failed (RuntimeError)"
    assert "fake-login" not in repr(res)


def test_slider_captcha_stops_the_chain():
    body = (FIX / "punish.jsonp").read_bytes()
    br = Browser(page(pdp_capture(A, body=body)))
    res = run(br)
    assert (res.status, res.block, res.reason) == ("final", True, "slider CAPTCHA")
    assert res.no_cache and res.warnings[0].startswith(ae.BLOCKED)
    punish_page = Captured(
        "https://www.aliexpress.com/_____tmd_____/punish?x5secdata=REDACTED", 200, "text/html"
    )
    res = run(Browser(page(punish_page)))
    assert res.status == "final" and res.block
    fetcher = Desc(A)
    browser = Browser(page(pdp_capture(A), pdp_capture(A, body=body)))
    res = run(
        browser,
        store=Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)}),
        fetcher=fetcher,
    )
    assert res.block and res.no_cache and not res.blocks and len(browser.calls) == 1
    assert not fetcher.calls


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (page(), "the page sent no item data"),
        (page(status=404), "HTTP 404"),
        (
            page(pdp_capture(A, body=b'{"ret":["FAIL_BIZ_X::nope"],"data":{}}')),
            "item data request failed",
        ),
        (page(html="<p>_____tmd_____ slide to verify</p>"), "slider CAPTCHA"),
    ],
)
def test_no_item_data(reply, reason):
    res = run(Browser(reply))
    # never "failed": the chain must not answer with the logged-out page instead
    assert res.reason == reason and res.status == "final"
    assert res.block == (reason == "slider CAPTCHA")
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    res = run(Browser(reply), store=store)
    # a failed logged-in load is reported as it is, never replaced by a logged-out sheet
    assert res.status == "final" and res.reason == reason


def test_region_not_applied_is_a_warning():
    res = run(Browser(page(pdp_capture(A, currency="USD"))))
    assert res.warnings == ["region not applied: the page asked in USD"]


def test_description_failure_is_a_warning():
    res = run(Browser(page(pdp_capture(A))), fetcher=Desc(A, fail=True))
    assert res.status == "ok" and res.warnings == ["the seller's description could not be loaded"]
    assert "(the seller's description could not be loaded)" in res.markdown


def test_ocr_reads_description_images():
    parser = OcrParser("rapidocr", markdown="Size chart 40 cm\n+\nMade of steel")
    res = run(
        Browser(page(pdp_capture(WELCOME), final=url(WELCOME))),
        pid=WELCOME,
        ocr_on=True,
        parser=parser,
    )
    images = ae.description_images(recorded(WELCOME)["desc"])
    assert images and len(parser.calls) == len(images)
    assert all(mime == "image/png" for _, mime in parser.seen)
    assert f"OCR: {len(images)} of {len(images)} description images read" in res.markdown
    assert "> Size chart 40 cm\n> Made of steel" in res.markdown and "> +" not in res.markdown
    (imgs,) = [b for b in res.blocks if isinstance(b, Images)]
    assert [i.src for i in imgs.items] == images
    assert imgs.items[0].ocr == "Size chart 40 cm\nMade of steel"


def test_fetch_ocr_requires_explicit_boolean_and_keeps_price_context(paths) -> None:
    from public_app import authenticated
    from starlette.testclient import TestClient

    from frankenweb import core
    from frankenweb.secrets import TokenHolder

    browser = Browser(page(pdp_capture(WELCOME), final=url(WELCOME)))
    runner, _ = shipped_runner(browser)
    parser = OcrParser("rapidocr", markdown="Size chart")
    app = core.Core(
        paths=paths,
        generation="test",
        tokens=TokenHolder(),
        recorder=None,
        chains=runner.chains,
        slots={
            "scrapling-http": chains.Slot(Desc(WELCOME), "free"),
            browser.id: chains.Slot(browser, "free"),
            parser.id: chains.Slot(parser, "free"),
        },
        routes=routes.load(),
    )
    body = {"url": url(WELCOME), "format": "json"}
    with TestClient(authenticated(app)) as client:
        assert client.post("/v0/fetch", json={**body, "ocr": "true"}).status_code == 422
        assert not browser.calls
        assert client.post("/v0/fetch", json=body).status_code == 200
        assert not parser.calls
        response = client.post("/v0/fetch", json={**body, "ocr": True})
    env = json.loads(response.json()["blocks"][0])
    assert parser.calls and "Size chart" in env["markdown"]
    assert env["status"] == "ok" and "4.89" not in env["markdown"]
    (variants,) = [b for b in env["blocks"] if b["type"] == "variants"]
    assert "regular prices only" in variants["prices"]
    assert variants["rows"][0]["sku"]


def test_ocr_without_an_engine_or_switched_off():
    res = run(Browser(page(pdp_capture(WELCOME), final=url(WELCOME))), pid=WELCOME, ocr_on=True)
    assert "OCR skipped: OCR engine not installed" in res.markdown
    res = run(
        Browser(page(pdp_capture(WELCOME), final=url(WELCOME))),
        pid=WELCOME,
        parser=OcrParser("rapidocr"),
    )
    assert "OCR off for this crawl" in res.markdown


def test_too_large_images_are_skipped():
    class Big(Desc):
        async def fetch(self, url, opts):
            link = url
            reply = await super().fetch(link, opts)
            if "desc.htm" not in link:
                return EngineReply("ok", 200, link, "image/png", raw=PNG * 1000)
            return reply

    parser = OcrParser("rapidocr")
    res = run(
        Browser(page(pdp_capture(WELCOME), final=url(WELCOME))),
        pid=WELCOME,
        ocr_on=True,
        parser=parser,
        fetcher=Big(WELCOME),
    )
    assert parser.calls == [] and "download failed or image too large" in res.markdown


# ---------------------------------------------------------------- through the runner


def test_runner_hands_the_route_its_browser_and_stops_on_a_captcha():
    import copy
    import tomllib

    from routefakes import REPO

    base = tomllib.loads((REPO / "chains.toml").read_text())
    d = copy.deepcopy(base)
    d["steps"].update(http=["http"], browser=[], stealth=["patchright-stealth"], paid=[])
    body = (FIX / "punish.jsonp").read_bytes()
    br = Browser(page(pdp_capture(A, body=body)))
    http = Desc(A)
    engines = {"http": chains.Slot(http, "free"), "patchright-stealth": chains.Slot(br, "free")}
    runner = chains.Runner(chains.parse(d), engines, None, env={}, routes=routes.load())
    res = asyncio.run(runner.run(f"https://de.aliexpress.com/item/{A}.html?spm=x", 5))
    assert res.status == "blocked" and res.step == "route:aliexpress-item"
    assert res.tiers_tried == ["route:aliexpress-item: blocked (slider CAPTCHA)"]
    assert br.calls == [url(A)] and http.calls == [] and res.no_cache


SHELL = "<html><head><title>AliExpress</title></head><body><div id=root></div></body></html>"
RENDERED = (
    "<html><head><title>Widget</title></head><body><article><h1>Widget</h1>"
    "<p>Welcome deal: GBP 0.99 for new shoppers only.</p><p>" + "spec text " * 120 + "</p>"
    "</article></body></html>"
)


def shipped_runner(browser, *, load=True):
    """The repo chains.toml as it deploys, with fakes for its two engines."""
    import tomllib

    from routefakes import REPO

    http = FakeFetcher(
        "scrapling-http", reply=EngineReply("ok", 200, url(A), "text/html", html=SHELL)
    )
    engines = {
        "scrapling-http": chains.Slot(http, "free"),
        "patchright-stealth": chains.Slot(browser, "free"),
    }
    plan = chains.parse(tomllib.loads((REPO / "chains.toml").read_text()))
    from frankenweb.engines.base import EngineContext
    from frankenweb.engines.trafilatura import MainContent

    main = MainContent(EngineContext("trafilatura", "2.3.1"))
    return chains.Runner(plan, engines, main, env={}, routes=routes.load() if load else {}), http


@pytest.mark.parametrize(
    "browser",
    [
        Browser(page(html=RENDERED)),  # the pdp answer never came
        Browser(page(pdp_capture(A, body=b"[" * 100_000 + b"]" * 100_000), html=RENDERED)),
        Browser(RuntimeError("driver gone")),  # the route raises
    ],
)
def test_an_aliexpress_item_never_ends_ok_without_the_route(browser):
    runner, http = shipped_runner(browser)
    res = asyncio.run(runner.run(url(A), 5))
    assert res.status == "error" and res.markdown == "" and "0.99" not in res.markdown
    assert res.step == "route:aliexpress-item" and res.no_cache
    assert http.calls == [] and len(res.attempts) == 1
    assert res.warnings[-1].startswith("aliexpress-item: ")


def test_without_the_route_loaded_nothing_answers():
    runner, http = shipped_runner(Browser(page(html=RENDERED)), load=False)
    res = asyncio.run(runner.run(url(A), 5))
    assert res.status == "error" and http.calls == []
    assert res.tiers_tried == ["route:aliexpress-item: skipped (route not loaded)"]


@pytest.mark.parametrize(
    "alias",
    [
        "www.aliexpress.com./item",
        "aliexpress。us/I",
        "aliexpress.com/%69tem",
        "aliexpress.com/a/../item",
    ],
)
def test_item_aliases_cannot_fall_through_to_generic_steps(alias: str) -> None:
    runner, http = shipped_runner(Browser(page(html=RENDERED)))
    res = asyncio.run(runner.run(f"https://{alias}/{A}.html", 5))
    assert res.status == "error" and res.no_cache and not res.markdown
    assert not http.calls


def test_redirect_to_an_item_cannot_return_an_unmarked_welcome_deal() -> None:
    runner, http = shipped_runner(Browser(page(html=RENDERED)))
    http.reply = EngineReply("ok", 200, url(A), "text/html", html=RENDERED)
    res = asyncio.run(runner.run("https://example.test/link", 5))
    assert res.status == "error" and res.no_cache and not res.markdown
    assert "requires its site route" in res.warnings[0]


@pytest.mark.parametrize(
    "link",
    [
        f"https://www.aliexpress.us/item/{A}.html",
        f"https://aliexpress.com/item/{A}.html",
        f"https://www.aliexpress.com/i/{A}.html",
        f"https://m.aliexpress.us/i/{A}.html?x=1",
    ],
)
def test_every_item_url_form_goes_to_the_route(link):
    br = Browser(page(pdp_capture(A)))
    runner, _ = shipped_runner(br)
    res = asyncio.run(runner.run(link, 5))
    assert res.status == "ok" and res.step == "route:aliexpress-item" and br.calls == [url(A)]


def test_a_look_alike_host_is_not_an_aliexpress_page():
    import tomllib

    from routefakes import REPO

    plan = chains.parse(tomllib.loads((REPO / "chains.toml").read_text()))
    assert plan.site_for(f"https://notaliexpress.com/item/{A}.html") is None
    assert plan.site_for(f"https://example.test/www.aliexpress.com/item/{A}.html") is None


def test_site_rules_do_not_catch_look_alike_hosts():
    import tomllib

    from routefakes import REPO

    plan = chains.parse(tomllib.loads((REPO / "chains.toml").read_text()))
    assert plan.site_for("https://evilreddit.com/r/x/") is None
    assert plan.site_for("https://notthingiverse.com/thing:5") is None
    found = plan.site_for("https://old.reddit.com/r/x/")
    assert found is not None and found.route == "reddit-json"
    found = plan.site_for("https://thingiverse.com/thing:5")
    assert found is not None and found.route == "thingiverse"


def test_a_huge_description_is_cut_before_parsing():
    class Huge(Desc):
        async def fetch(self, url, opts):
            if "desc.htm" in url:
                self.calls.append(url)
                return EngineReply("ok", 200, url, "text/html", raw=b"<p>word</p>" * 200_000)
            return await super().fetch(url, opts)

    res = run(Browser(page(pdp_capture(A))), fetcher=Huge(A))
    assert res.status == "ok"
    assert res.warnings == [
        f"the seller's description was cut at {ae.DESC_PARSE_CHARS:,} characters"
    ]


@pytest.mark.parametrize("single", [True, False])
def test_bulk_prices_require_verified_login(single: bool) -> None:
    result = ae.pdp_result(recorded(A)["pdp"]) or {}
    sku = ae.item_data(result, A)["variants"][0]["sku_id"]
    result["LADDER_PRICE"] = {
        "ladderPriceViewMap": {sku: [{"bulkQuantity": 2, "bulkPrice": {"value": 0.5}}]}
    }
    item = ae.item_data(result, A)
    if single:
        item["variants"] = item["variants"][:1]
        item["option_groups"] = []
    assert "£0.50 each" in ae.item_markdown(item, url(A), session=ae.LOGGED_IN)
    for state in (ae.NO_SESSION, ae.EXPIRED, ae.SESSION_ERROR):
        md = ae.item_markdown(item, url(A), session=state)
        assert "£0.50 each" not in md and "Bulk" not in md


def test_seller_downloads_are_confined_to_the_cdn() -> None:
    http = Desc(A)
    ctx = context(url(A), fetcher=http, ocr=OcrParser("rapidocr"))
    route = ae.AliExpressRoute()
    bad = [
        "https://localhost/image",
        "https://evilalicdn.com/image",
        "https://x.alicdn.com@other.test/image",
        "http://x.alicdn.com/image",
        "https://other.test\\@x.alicdn.com/image",
    ]
    for link in bad:
        assert asyncio.run(route._description(ctx, link)) is None
    good = ["https://x.alicdn.com/image", "https://pdp.aliexpress-media.com/image"]
    asyncio.run(route._ocr(ctx, bad + good, time.monotonic() + 5))
    assert http.calls == good and all(not opt.follow_redirects for opt in http.opts)


def test_ocr_recogniser_inherits_the_remaining_route_time() -> None:
    deadlines: list[float] = []

    class Parser(OcrParser):
        async def parse_until(
            self, raw: bytes, mime: str, url: str, deadline: float
        ) -> EngineReply:
            deadlines.append(deadline)
            return EngineReply("ok", 200, url)

    route = ae.AliExpressRoute(ocr.Limits(budget_s=30))
    ctx = context(url(A), fetcher=Desc(A), ocr=Parser("rapidocr"))
    deadline = time.monotonic() + 2
    asyncio.run(route._ocr(ctx, ["https://x.alicdn.com/image"], deadline))
    assert len(deadlines) == 1 and deadlines[0] < deadline - 0.5


def test_slow_ocr_preserves_the_item_at_the_route_deadline() -> None:
    class Slow(OcrParser):
        async def parse(
            self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
        ) -> EngineReply:
            await asyncio.sleep(1)
            return EngineReply("ok", 200, url)

    runner, _ = shipped_runner(Browser(page(pdp_capture(A))))
    runner.engines["scrapling-http"] = chains.Slot(Desc(A), "free")
    runner.engines["ocr"] = chains.Slot(Slow("ocr"), "free")
    res = asyncio.run(runner.run(url(A), 0.1, opts=chains.RequestOpts(ocr=True)))
    assert res.status == "ok" and 160.49 in all_prices(res.blocks)
    assert "OCR skipped" in res.markdown and "OCR time budget" in res.warnings[0]
    assert len(res.attempts) == 1 and res.attempts[0].outcome == "ok"


@pytest.mark.parametrize(
    "capture",
    [
        pdp_capture(B),
        pdp_capture(A, body=json.dumps(recorded(B)["pdp"]).encode()),
        pdp_capture(B, body=json.dumps(recorded(A)["pdp"]).encode()),
        replace(pdp_capture(A), status=503),
        replace(pdp_capture(A), url=pdp_capture(A).url.replace("acs.aliexpress.com", "x.test")),
        replace(pdp_capture(A), url=pdp_capture(A).url.replace("/h5/", "/other/")),
        replace(pdp_capture(A), url=pdp_capture(A).url.partition("?")[0]),
        pdp_capture(A, body=b'{"ret":["SUCCESS"],"data":{"result":{"junk":true}}}'),
    ],
)
def test_unrelated_captures_never_produce_a_sheet(capture: Captured) -> None:
    res = run(Browser(page(capture)))
    assert res.status == "final" and res.no_cache and not res.markdown and not res.blocks


def test_region_and_product_come_from_the_same_capture() -> None:
    res = run(Browser(page(pdp_capture(B, "USD"), pdp_capture(A), pdp_capture(B))))
    assert res.status == "ok" and not res.warnings
    assert res.title == recorded(A)["pdp"]["data"]["result"]["PRODUCT_TITLE"]["text"]


@pytest.mark.parametrize(
    "final", [url(B), "https://other.test/", url(A).replace("https:", "http:")]
)
def test_changed_item_destination_is_rejected(final: str) -> None:
    res = run(Browser(page(pdp_capture(A), final=final)))
    assert res.status == "final" and res.no_cache and not res.blocks


def test_failed_page_cannot_supply_product_data() -> None:
    res = run(Browser(page(pdp_capture(A), status=503)))
    assert res.status == "final" and res.no_cache and not res.blocks


@pytest.mark.parametrize(
    ("domain", "path"),
    [
        ("login.aliexpress.com", "/"),
        (".aliexpress.com", "/login"),
        ("www.aliexpress.com", "/"),
        ("acs.aliexpress.com", "/"),
        (".aliexpress.com", "/item"),
        (".aliexpress.com", "/h5"),
    ],
)
@pytest.mark.parametrize("before", [True, False])
def test_signed_in_prices_need_applicable_login_on_both_requests(
    domain: str, path: str, before: bool
) -> None:
    class MarkerStore(Store):
        def logged_in(self, name: str, cookies: list[dict]) -> bool:
            return any(c["name"] == "_hvn_login" for c in cookies)

    restricted = [dict(COOKIES[0], domain=domain, path=path), COOKIES[1]]
    initial, after = (restricted, COOKIES) if before else (COOKIES, restricted)
    store = MarkerStore({"aliexpress": Session("aliexpress", "logged_in", initial)})
    br = Browser(page(pdp_capture(WELCOME), final=url(WELCOME)), after=after)
    res = run(br, pid=WELCOME, store=store)
    assert res.status == "ok" and res.no_cache and res.cache_variant == ""
    assert "regular prices only" in res.markdown and "4.89" not in res.markdown
    assert set(all_prices(res.blocks)) == {12.04}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("preference", "en"),
        ("_hvn_login", ""),
        ("_hvn_login", "  "),
        ("xman_us_t", "x_lid="),
        ("xman_us_t", "x_lid=&region=uk"),
        ("xman_us_t", "other_x_lid=abc"),
        ("xman_us_t", "x_lid=%20"),
    ],
)
@pytest.mark.parametrize("before", [True, False])
def test_alias_requires_a_nonempty_site_login(name: str, value: str, before: bool) -> None:
    limited = [dict(COOKIES[0], name=name, value=value)]
    initial, after = (limited, COOKIES) if before else (COOKIES, limited)
    store = Store({"shop": Session("shop", "logged_in", initial)})
    browser = Browser(page(pdp_capture(WELCOME), final=url(WELCOME)), after=after)
    res = run(browser, pid=WELCOME, store=store, session="shop")
    assert res.status == "ok" and res.no_cache and not res.cache_variant
    assert "regular prices only" in res.markdown and "4.89" not in res.markdown
    assert set(all_prices(res.blocks)) == {12.04}


def test_alias_with_nonempty_login_id_can_show_session_prices() -> None:
    jar = [dict(COOKIES[0], name="xman_us_t", value="region=uk&x_lid=example")]
    store = Store({"shop": Session("shop", "logged_in", jar)})
    browser = Browser(page(pdp_capture(A)), after=jar)
    res = run(browser, store=store, session="shop")
    assert "your own" in res.markdown and res.cache_variant == "session" and not res.no_cache


@pytest.mark.parametrize(
    "error",
    [
        SessionUnreadable("session aliexpress: the 1Password Connect read timed out"),
        SessionUnknown("AliExpress session unknown: Connect timed out"),
    ],
)
def test_an_unreadable_session_fails_fast_without_a_page_load(error) -> None:
    """A saved login may exist but 1Password did not give it: no logged-out sheet
    (new-shopper prices), no browser load that could run to the deadline."""
    br = Browser(page(pdp_capture(A)))
    # SessionUnknown: the core resolves it, the store has no entry for the site.
    unknown = isinstance(error, SessionUnknown)
    ctx = context(
        url(A),
        browser=br,
        browser_id=br.id,
        fetcher=Desc(A),
        fetcher_id="http",
        sessions=Store() if unknown else Store({"aliexpress": error}),
        session="aliexpress",
        resolved=error if unknown else None,
    )
    started = time.monotonic()
    res = asyncio.run(ae.AliExpressRoute().run(ctx))
    assert time.monotonic() - started < 1
    assert br.calls == []
    assert res.status == "final" and res.no_cache
    assert res.reason.startswith("the AliExpress session could not be read (")
    assert str(error) in res.reason


def test_a_locked_store_still_loads_logged_out() -> None:
    """Locked (no token at all) keeps plan 3.2: a labelled logged-out sheet."""
    br = Browser(page(pdp_capture(A)))
    res = run(br, store=Store({"aliexpress": SessionError("session locked", locked=True)}))
    assert br.calls and "could not be read (session locked)" in res.markdown
