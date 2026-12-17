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
from frankenweb.routes.aliexpress_search import AliExpressSearchRoute, _products
from frankenweb.routes.base import Session

URL = "https://www.aliexpress.com/w/wholesale-v100-32g-sxm2.html?SortType=total_tranpro_desc&page=2"
FIXTURE = HERE / "aliexpress" / "search-guest.html"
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


def test_scrubbed_page_returns_ranked_cards_and_links_without_guest_prices() -> None:
    result = run(EngineReply("ok", 200, URL, html=FIXTURE.read_text()))
    links, table = result.blocks
    assert result.status == "ok"
    assert isinstance(links, Links) and isinstance(table, Table)
    assert len(table.rows) == len(links.items) == 3
    assert "logged out" in table.caption
    assert all(not row[3] for row in table.rows)
    first = table.rows[0]
    assert first == [
        "1005009880109662",
        "https://www.aliexpress.com/item/1005009880109662.html",
        "V100 32GB SXM2 GPU 699-2G503-0203-200 Graphics Accelerator",
        "",
        "82",
        "4.6",
        "",
        "Free shipping",
    ]
    assert links.items[0].href == first[1]
    assert "Cookie Notice" not in result.markdown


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
def test_prices_require_login_and_skip_welcome_prices_even_with_login(session_survives) -> None:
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
    assert table.rows[0][3] == "£921.12" and table.rows[0][6] == "Test GPU Store"
    assert table.rows[1][3] == ("£342.79" if session_survives else "")
    assert ("your own, logged in" in table.caption) == session_survives
    assert ("expired" in table.caption) != session_survives
    assert result.cache_variant == ("session" if session_survives else "")
    assert result.no_cache != session_survives
    assert "872.16" not in result.markdown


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
