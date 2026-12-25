import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from routefakes import HERE, Store, context
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import Captured, EngineReply
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.envelope.types import Links, Table
from frankenweb.paths import resolve
from frankenweb.routes import aliexpress as ae
from frankenweb.routes.aliexpress_search import AliExpressSearchRoute, _products
from frankenweb.routes.base import Session, SessionUnreadable

URL = "https://www.aliexpress.com/w/wholesale-v100-32g-sxm2.html?SortType=total_tranpro_desc&page=2"
FIXTURE = HERE / "aliexpress" / "search-guest.html"
LIVE = HERE / "aliexpress" / "search-live-guest.html"
COOKIES = [{"name": "_hvn_login", "value": "fake-login", "domain": ".aliexpress.com", "path": "/"}]


def test_config_selects_the_route_and_keeps_query() -> None:
    engine = "patchright-stealth"
    cfg = chains.load(resolve(), use_local=False, env={}, browser_ids={engine})
    for host in ("www.aliexpress.com", "aliexpress.com", "de.aliexpress.us", "aliexpress.us"):
        url = URL.replace("www.aliexpress.com", host)
        site = cfg.site_for(url)
        assert site and site.chain == () and site.browser == engine and site.session == "aliexpress"
        assert routes.load()[site.route].target(url) == URL
    assert cfg.site_for(URL.replace("www.aliexpress.com", "fake-aliexpress.com")) is None
    assert AliExpressSearchRoute().target(URL.replace("32g-sxm2", "%2Fother")) is None


def test_scrubbed_page_returns_ranked_cards_and_links_with_regular_guest_prices() -> None:
    result = run(EngineReply("ok", 200, URL, html=FIXTURE.read_text()))
    links, table = result.blocks
    assert result.status == "ok"
    assert isinstance(links, Links) and isinstance(table, Table)
    assert table.columns[3:5] == ["Price", "Deal"]
    assert len(table.rows) == len(links.items) == 3
    assert "logged out" in table.caption
    first = table.rows[0]
    # The welcome-deal sale price never becomes the price, and this card names no other.
    assert first == [
        "1005009880109662",
        "https://www.aliexpress.com/item/1005009880109662.html",
        "V100 32GB SXM2 GPU 699-2G503-0203-200 Graphics Accelerator",
        "",
        "Welcome deal £872.16",
        "82",
        "4.6",
        "",
        "Free shipping",
    ]
    assert [row[3:5] for row in table.rows[1:]] == [["£342.79", ""], ["£1,277.79", ""]]
    assert links.items[0].href == first[1]
    assert "Cookie Notice" not in result.markdown


def test_live_guest_page_fills_store_shipping_and_regular_prices() -> None:
    result = run(EngineReply("ok", 200, URL, html=LIVE.read_text()))
    table = result.blocks[1]
    assert isinstance(table, Table)
    rows = {row[0]: row for row in table.rows}
    assert len(rows) == 8
    assert all(row[3].startswith("£") for row in rows.values())
    assert sum(bool(row[7]) for row in rows.values()) == 3
    assert sum(bool(row[8]) for row in rows.values()) == 4
    # Free shipping first, the delivery estimate after it.
    assert rows["1005013362933466"][3:5] == ["£5.97", ""]
    assert rows["1005013362933466"][8] == "Free shipping; Delivery: Dec. 31 - Jan. 05"
    # Sponsored cards name their store; the threshold text loses its full-width pound.
    assert rows["1005008232895408"][7:] == ["Shop Apphone Store", "Free shipping over £8.00"]
    assert rows["1005007306724394"][8] == "Delivery: Jan 01 - 04"
    # Welcome free-gift cards send no price module: regular price from the card log,
    # the welcome price only in Deal.
    assert rows["1005010225246671"][3:5] == ["£2.88", "Welcome deal £0.30"]
    assert rows["1005010225246671"][7] == "Cohai Store"
    assert rows["1005006135436632"][3:5] == ["£1.27", "Welcome deal"]
    # Eligible for a free gift, but the card price is the regular one: no deal.
    assert rows["1005012445970578"][3:5] == ["£2.23", ""]
    assert rows["1005006170797767"][8] == ""
    assert rows["1005012531605835"][3:5] == ["£669.79", ""]
    assert "0.30" not in " ".join(row[3] for row in rows.values())


@pytest.mark.parametrize(
    "label", ["welcome_price", "welcomePrice", "newcomer_deal", "new_shopper", "first-order"]
)
def test_welcome_label_forms_keep_the_deal_out_of_price(label: str) -> None:
    item = {
        "productId": "1005000000000001",
        "title": {"displayTitle": "Test cable"},
        "prices": {
            "salePrice": {"priceType": label, "currencyCode": "GBP", "minPrice": 0.99},
            "originalPrice": {"currencyCode": "GBP", "minPrice": 4.5},
        },
    }
    table = run(EngineReply("ok", 200, URL, html=page_with([item]))).blocks[1]
    assert isinstance(table, Table)
    assert table.rows[0][3:5] == ["£4.50", "Welcome deal £0.99"]


def test_paid_shipping_text_and_store_module() -> None:
    item = {
        "productId": "1005000000000002",
        "title": {"displayTitle": "Test charger"},
        "prices": {"salePrice": {"currencyCode": "GBP", "minPrice": 3.2}},
        "store": {"storeName": "Test Store"},
        "sellingPoints": [
            {
                "source": "shipping_fee_atm",
                "materials": [
                    {"materialCode": "atm_text", "type": "TEXT", "value": "<b>+£1.99 shipping</b>"}
                ],
            },
            {"source": "FAB", "materials": [{"type": "TEXT", "value": "Fast charge"}]},
        ],
    }
    table = run(EngineReply("ok", 200, URL, html=page_with([item]))).blocks[1]
    assert isinstance(table, Table)
    assert table.rows[0][7:] == ["Test Store", "+£1.99 shipping"]


def test_rewritten_search_path_is_still_read() -> None:
    final = "https://www.aliexpress.com/w/wholesale-v100-sxm2-32g.html?page=2"
    result = run(EngineReply("ok", 200, final, html=FIXTURE.read_text()))
    assert result.status == "ok" and len(result.blocks[1].rows) == 3
    other = run(EngineReply("ok", 200, "https://www.aliexpress.com/p/other.html", html=""))
    assert other.status == "final" and other.reason == "unexpected AliExpress search page"


def test_router_projects_product_links_from_the_search_route() -> None:
    paths = resolve()
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, URL, html=FIXTURE.read_text())
    )
    router = core.Core(
        paths,
        "test",
        core.TokenHolder(),
        None,
        chains=chains.load(paths, use_local=False, env={}, browser_ids={browser.id}),
        routes=routes.load(),
        slots={browser.id: chains.Slot(browser, "free")},
    )
    client = TestClient(core.make_app(router, admin=True))
    response = client.post(
        "/v0/fetch",
        json={"url": URL, "format": "json", "fields": ["blocks.links"], "wait_ms": 6000},
    )
    assert response.status_code == 200
    envelope = json.loads(response.json()["blocks"][0])
    assert len(envelope["blocks"]) == 1 and len(envelope["blocks"][0]["items"]) == 3
    assert browser.calls == [URL]
    assert browser.opts[0].wait and browser.opts[0].wait.ms == 6000


@pytest.mark.parametrize("session_survives", [True, False])
def test_session_labels_prices_and_welcome_prices_stay_out_even_with_login(
    session_survives,
) -> None:
    items = _products(FIXTURE.read_text())
    assert items
    first = items[0]
    first["prices"]["originalPrice"] = {"currencyCode": "GBP", "minPrice": 921.12}
    first["store"] = {"storeName": "Test GPU Store"}
    html = page_with(items)
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    result = run(EngineReply("ok", 200, URL, html=html), store, COOKIES if session_survives else [])
    table = result.blocks[1]
    assert isinstance(table, Table)
    assert table.rows[0][3:5] == ["£921.12", "Welcome deal £872.16"]
    assert table.rows[0][7] == "Test GPU Store"
    assert table.rows[1][3] == "£342.79"
    assert ("your own, logged in" in table.caption) == session_survives
    assert ("expired" in table.caption) != session_survives
    if not session_survives:
        assert "only in the Deal column" in table.caption
        assert "leaves them out" not in table.caption
    assert result.cache_variant == ("session" if session_survives else "")
    assert result.no_cache != session_survives


def test_empty_search_differs_from_unknown_page_and_challenge() -> None:
    reply = EngineReply("ok", 200, URL, html=page_with([]))
    empty = run(reply)
    assert empty.status == "ok" and "search results (0)" in empty.title
    missing = run(replace(reply, html="<a href='/cookie'>Cookie Notice</a>"))
    assert missing.status == "final" and missing.no_cache and not missing.blocks
    blocked = run(
        replace(
            reply,
            captured=[
                Captured("https://www.aliexpress.com/_____tmd_____/punish", 200, "text/html")
            ],
        )
    )
    assert blocked.status == "final" and blocked.block and blocked.no_cache and not blocked.blocks


def page_with(items: list) -> str:
    return (
        "<script>window._dida_config_._init_data_= wrap("
        + json.dumps({"mods": {"itemList": {"content": items}}})
        + ");</script>"
    )


def run(reply: EngineReply, store: Store | None = None, remaining: list | None = None):
    async def cookies() -> list:
        return remaining or []

    page = SimpleNamespace(context=SimpleNamespace(cookies=cookies))
    browser = FakeBrowser("patchright-stealth", reply=reply, page=page)
    result = asyncio.run(
        AliExpressSearchRoute().run(
            context(
                URL, browser=browser, browser_id=browser.id, session="aliexpress", sessions=store
            )
        )
    )
    assert browser.calls == [URL]
    return result


@pytest.mark.parametrize(
    "state", [ae.PriceState.GUEST, ae.PriceState.UNKNOWN, ae.NO_SESSION, ae.EXPIRED]
)
def test_search_caption_names_the_deal_column(state) -> None:
    line = ae.session_line(state, "test", search=True)
    assert "sale price" in line and "only in the Deal column" in line
    assert "regular prices only" not in line and "leaves them out" not in line
    assert "regular prices only" in ae.session_line(state, "test")


def test_search_fails_fast_when_the_session_is_unreadable() -> None:
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("ok", 200, URL, html=""))
    store = Store(
        {"aliexpress": SessionUnreadable("session aliexpress: the 1Password Connect read failed")}
    )
    ctx = context(URL, browser=browser, browser_id=browser.id, session="aliexpress", sessions=store)
    result = asyncio.run(AliExpressSearchRoute().run(ctx))
    assert browser.calls == []
    assert result.status == "final" and result.no_cache
    assert "Connect read failed" in result.reason
