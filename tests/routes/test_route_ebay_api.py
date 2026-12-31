"""Offline Browse API replay with scrubbed UK responses and a variation group."""

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest
from routefakes import HERE, REPO, Store, context

from frankenweb import cache, chains, core, routes
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.types import Images, Table
from frankenweb.paths import Paths
from frankenweb.routes.base import Session
from frankenweb.routes.ebay_api import (
    BROWSE,
    OAUTH_ENDPOINT,
    EbayApi,
    marketplace,
    query,
    search_params,
)
from frankenweb.secrets import OpError, TokenHolder

ITEM = "https://www.ebay.co.uk/itm/287815071898"
US_ITEM = "https://www.ebay.com/itm/Example-item/287815071898?var=12345"
SEARCH = "https://www.ebay.co.uk/sch/i.html?_nkw=usb+c+docking+station"
DETAIL = f"{BROWSE}/item/get_item_by_legacy_id?legacy_item_id=287815071898"
GROUP = f"{BROWSE}/item/get_items_by_item_group?item_group_id=287815071898"
SUMMARY = f"{BROWSE}/item_summary/search?q=usb+c+docking+station&limit=50"
REPLAY = json.loads((HERE / "ebay-browse-live.json").read_text())


class Keys(TokenHolder):
    def __init__(self) -> None:
        super().__init__()
        self.set(b"fake-connect-token")
        self.reads: list[list[str]] = []

    def list_items(self, vault: str) -> list[dict]:
        assert vault == "web-sessions"
        return [{"id": "keyitem", "title": "eBay API (frankenweb)", "vault": {"id": "vault1"}}]

    def run_op(self, args: list[str]) -> bytes:
        # By ID: op cannot look up a title with parentheses through Connect.
        assert args == ["item", "get", "keyitem", "--vault", "vault1", "--format", "json"]
        self.reads.append(args)
        return json.dumps(
            {
                "fields": [
                    {"id": "username", "label": "key name", "value": "fake-app"},
                    {"id": "credential", "value": "fake-cert"},
                ]
            }
        ).encode()


def api_reply(url: str, data: dict[str, Any], status: int = 200) -> EngineReply:
    return EngineReply(
        "ok" if status == 200 else "failed",
        status,
        url,
        "application/json",
        raw=json.dumps(data).encode(),
    )


def replay(url: str) -> EngineReply:
    data = {
        OAUTH_ENDPOINT: {"access_token": "fake-access-token", "expires_in": 60},
        DETAIL: REPLAY["item"],
        SUMMARY: REPLAY["search"],
    }
    return api_reply(url, data[url])


def test_item_and_search_replay_without_browser() -> None:
    keys = Keys()
    http = FakeFetcher("http", reply=replay)
    browser = FakeBrowser("browser")
    route = routes.load(keys)["ebay"]

    async def read() -> None:
        item, search = await asyncio.gather(
            route.run(context(ITEM, fetcher=http, fetcher_id=http.id, browser=browser)),
            route.run(context(SEARCH, fetcher=http, fetcher_id=http.id, browser=browser)),
        )
        assert item.status == "ok"
        assert item.title.startswith("Dell WD19TB")
        assert "Price: GBP 31.38" in item.markdown
        assert "Seller: hami-3701 (100.0% positive, 124 feedback)" in item.markdown
        assert "Shipping: Economy Delivery, GBP 3.38" in item.markdown
        assert "Item location: GB" in item.markdown
        assert "Returns: Returns excluded" in item.markdown
        assert "Listing description replaced to remove seller details." in item.markdown
        assert "| Brand | Dell |" in item.markdown
        assert search.status == "partial"
        assert "Showing 3 of 12330 results." in search.markdown
        assert f"[View item](<{ITEM}>)" in search.markdown
        assert isinstance(search.blocks[0], Table)
        assert browser.calls == []

    asyncio.run(read())
    assert sorted(http.calls) == sorted([OAUTH_ENDPOINT, DETAIL, SUMMARY])
    assert keys.reads == [["item", "get", "keyitem", "--vault", "vault1", "--format", "json"]]
    grant = http.opts[0]
    assert grant.post_form == {
        "grant_type": "client_credentials",
        "scope": "https://api.ebay.com/oauth/api_scope",
    }
    assert grant.headers["Authorization"] == "Basic ZmFrZS1hcHA6ZmFrZS1jZXJ0"
    assert all(not opts.follow_redirects and not opts.cookies for opts in http.opts)
    assert all(
        opts.headers
        == {
            "Authorization": "Bearer fake-access-token",
            "X-EBAY-C-MARKETPLACE-ID": "EBAY_GB",
        }
        for opts in http.opts[1:]
    )


def test_token_renewed_after_expiry_and_forgotten_on_reload() -> None:
    keys = Keys()
    http = FakeFetcher("http", reply=replay)
    now = 0.0
    api = EbayApi(keys, clock=lambda: now)
    ctx = context(ITEM, fetcher=http, fetcher_id=http.id)

    async def read() -> None:
        nonlocal now
        for instant in (0.0, 59.0, 60.0):
            now = instant
            assert (await api.run(ctx, "287815071898", None, "")).status == "ok"
        assert http.calls.count(OAUTH_ENDPOINT) == 2
        assert len(keys.reads) == 1
        keys.set(b"replacement-service-account")
        assert (await api.run(ctx, "287815071898", None, "")).status == "ok"

    asyncio.run(read())
    assert len(keys.reads) == 2
    assert http.calls.count(OAUTH_ENDPOINT) == 3


@pytest.mark.parametrize("url", [ITEM, US_ITEM])
def test_group_with_and_without_selected_variation(url: str) -> None:
    blue = {
        "itemId": "v1|287815071898|12345",
        "title": "Portable dock",
        "price": {"currency": "GBP", "value": "5.00"},
        "condition": "New",
        "localizedAspects": [{"name": "Colour", "value": "Blue"}],
        "image": {"imageUrl": "https://i.ebayimg.com/example-blue.jpg"},
        "primaryItemGroup": {"itemGroupId": "287815071898"},
    }
    red = {
        **blue,
        "itemId": "v1|287815071898|67890",
        "price": {"currency": "GBP", "value": "6.00"},
        "localizedAspects": [{"name": "Colour", "value": "Red"}],
        "image": {"imageUrl": "https://i.ebayimg.com/example-red.jpg"},
        "additionalImages": [blue["image"], {"imageUrl": "https://i.ebayimg.com/example-side.jpg"}],
    }
    group = {
        "items": [blue, red],
        "commonDescriptions": [
            {
                "itemIds": [blue["itemId"], red["itemId"]],
                "description": "<p>USB-C dock.</p><script>noise</script>",
            }
        ],
    }

    def reply(link: str) -> EngineReply:
        if link == GROUP:
            return api_reply(link, group)
        if link == DETAIL + "&legacy_variation_id=12345":
            return api_reply(link, blue)
        if link == DETAIL:
            return api_reply(link, {"errors": [{"errorId": 11001}]}, 404)
        return replay(link)

    http = FakeFetcher("http", reply=reply)
    route = routes.load(Keys())["ebay"]
    result = asyncio.run(route.run(context(url, fetcher=http, fetcher_id=http.id)))
    assert result.status == "ok"
    assert "Colour = Blue (shown above) | GBP 5.00" in result.markdown
    assert "Colour = Red | GBP 6.00" in result.markdown
    if url == ITEM:
        # A bare ID selects no variation, so the headline must not read as the only price.
        assert "- Price range: GBP 5.00 to GBP 6.00" in result.markdown
        assert "- Price (first variation): GBP 5.00" in result.markdown
        assert "first of 2 variations" in result.markdown
        assert "## Item specifics (first variation)" in result.markdown
        assert not result.evidence.keys() & {"price", "variant"}
    else:
        assert "- Price: GBP 5.00" in result.markdown
        assert "Price range" not in result.markdown and "first variation" not in result.markdown
        assert result.evidence["price"][0].value == "5.00"
        assert result.evidence["variant"][0].value == "12345"
    assert "USB-C dock." in result.markdown and "noise" not in result.markdown
    assert isinstance(images := result.blocks[-1], Images)
    assert len(images.items) == 3
    assert http.calls[-1] == GROUP
    assert http.opts[-1].headers["X-EBAY-C-MARKETPLACE-ID"] == (
        "EBAY_US" if url == US_ITEM else "EBAY_GB"
    )


@pytest.mark.parametrize(("status", "variation"), [(400, False), (404, False), (404, True)])
@pytest.mark.parametrize("browser_result", ["refused", "listing", "no session"])
def test_missing_item_uses_saved_listing_when_readable(
    status: int, variation: bool, browser_result: str
) -> None:
    url = ITEM + ("?var=12345" if variation else "")
    detail = DETAIL + ("&legacy_variation_id=12345" if variation else "")

    def reply(link: str) -> EngineReply:
        if link == OAUTH_ENDPOINT:
            return replay(link)
        return api_reply(link, {"errors": [{"errorId": 11001}]}, 404 if link == GROUP else status)

    http = FakeFetcher("http", reply=reply)
    html = '<h1 class="x-item-title__mainTitle">Ended dock</h1><p>This listing ended.</p>'
    page = (
        EngineReply("ok", 200, url, "text/html", html=html)
        if browser_result == "listing"
        else EngineReply("blocked", 403, url, "text/html", html="<h1>Access denied</h1>")
    )
    browser = FakeBrowser("browser", reply=page)
    cookie = {"name": "s", "value": "v", "domain": ".ebay.co.uk", "path": "/", "secure": True}
    store = Store({"ebay": Session("ebay", "logged_in", [cookie])})
    ctx = context(
        url,
        fetcher=http,
        fetcher_id=http.id,
        browser=browser,
        browser_id=browser.id,
        sessions=store if browser_result != "no session" else None,
        session="ebay",
    )
    result = asyncio.run(routes.load(Keys())["ebay"].run(ctx))
    assert http.calls == [OAUTH_ENDPOINT, detail] + ([] if variation else [GROUP])
    assert browser.calls == ([] if browser_result == "no session" else [url])
    assert not result.block and not result.warnings
    if browser_result == "listing":
        assert result.status == "ok" and result.title == "Ended dock"
        assert result.cache_variant == "session"
    else:
        subject = "Item or selected variation" if variation else "Item"
        assert result.status == "final" and result.no_cache
        assert result.reason == f"{subject} unavailable through the eBay Browse API (HTTP 404)"


@pytest.mark.parametrize("failure", ["locked", "rejected", "api error", "malformed", ""])
def test_core_falls_back_with_warning_or_caches_the_api_result(paths: Paths, failure: str) -> None:
    def reply(url: str) -> EngineReply:
        if url == ITEM:
            html = (REPO / "tests" / "fixtures" / "ebay" / "listing.html").read_text()
            return EngineReply("ok", 200, url, "text/html", html=html)
        if url == OAUTH_ENDPOINT and failure == "rejected":
            return api_reply(
                url,
                {"error": "invalid_client", "error_description": "client authentication failed"},
                401,
            )
        if url == DETAIL and failure == "api error":
            return api_reply(url, {"errors": [{"message": "private diagnostic"}]}, 503)
        if url == DETAIL and failure == "malformed":
            return EngineReply("ok", 200, url, "application/json", raw=b"<html>")
        return replay(url)

    tokens = Keys() if failure != "locked" else TokenHolder()
    http = FakeFetcher("scrapling-http", reply=reply)
    plan = chains.load(replace(paths, defaults=REPO), use_local=False, env={})
    reader = core.Core(
        paths,
        "test",
        tokens,
        None,
        fetchers=[http],
        slots={http.id: chains.Slot(http, "free")},
        main_content=MainContent(EngineContext("trafilatura", "test")),
        converter=Converter(EngineContext("html-to-markdown", "test")),
        chains=plan,
        routes=routes.load(tokens),
        cache=cache.Cache(paths.cache, plan),
    )
    env, _ = asyncio.run(reader.fetch(ITEM))
    if not failure:
        cached, _ = asyncio.run(reader.fetch(ITEM))
        assert cached["from_cache"]
        assert "GBP 31.38" in env["markdown"]
        assert not env["warnings"] and not cached["warnings"]
        assert http.calls == [OAUTH_ENDPOINT, DETAIL]
        return
    assert "US $129.95" in env["markdown"]
    warning = {
        "locked": "no 1Password session",
        "rejected": "invalid_client / client authentication failed",
        "api error": "HTTP 503",
        "malformed": "unexpected response",
    }[failure]
    assert warning in " ".join(env["warnings"])
    assert "private diagnostic" not in json.dumps(env)
    assert http.calls[-1] == ITEM


def test_sold_search_stays_on_existing_read_path() -> None:
    keys = Keys()
    http = FakeFetcher("http")
    route = routes.load(keys)["ebay"]
    result = asyncio.run(route.run(context(SEARCH + "&LH_Sold=1", fetcher=http)))
    assert result.status == "failed"
    assert http.calls == [] and keys.reads == []


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("", {}),
        ("&_from=R40&_trksid=p2334524.m570.l1313&rt=nc&_odkw=dock&_osacat=0", {}),
        ("&_sacat=0", {}),
        ("&_sacat=58058", {"category_ids": "58058"}),
        ("&_sop=15", {"sort": "price"}),
        ("&_sop=16", {"sort": "-price"}),
        ("&_sop=10", {"sort": "newlyListed"}),
        ("&_sop=1", {"sort": "endingSoonest"}),
        ("&_sop=12", {}),
        ("&LH_BIN=1", {"filter": "buyingOptions:{FIXED_PRICE}"}),
        ("&LH_Auction=1", {"filter": "buyingOptions:{AUCTION}"}),
        ("&LH_BIN=1&LH_Auction=1", {"filter": "buyingOptions:{AUCTION|FIXED_PRICE}"}),
        ("&LH_ItemCondition=3000", {"filter": "conditionIds:{3000}"}),
        ("&LH_ItemCondition=1000%7C1500", {"filter": "conditionIds:{1000|1500}"}),
        ("&_udlo=10&_udhi=50.5", {"filter": "price:[10..50.5],priceCurrency:GBP"}),
        ("&_udlo=10", {"filter": "price:[10],priceCurrency:GBP"}),
        ("&_udhi=50", {"filter": "price:[..50],priceCurrency:GBP"}),
        ("&_pgn=1", {}),
        ("&_pgn=2", {"offset": "50"}),
        ("&_ipg=120&_pgn=3", {"limit": "120", "offset": "240"}),
        ("&_ipg=240", {"limit": "200"}),
        ("&LH_PrefLoc=1", {"filter": "itemLocationCountry:GB"}),
        ("&LH_PrefLoc=2", {}),
        ("&LH_TitleDesc=0", {}),
        (
            "&LH_BIN=1&LH_ItemCondition=3000&_udhi=40&LH_PrefLoc=1",
            {
                "filter": "buyingOptions:{FIXED_PRICE},conditionIds:{3000},"
                "price:[..40],priceCurrency:GBP,itemLocationCountry:GB"
            },
        ),
    ],
)
def test_search_url_maps_to_browse_params(extra: str, expected: dict[str, str]) -> None:
    params = search_params(query(SEARCH + extra), "EBAY_GB")
    assert params == {"q": "usb c docking station", "limit": "50", **expected}


def test_search_price_currency_and_country_follow_the_marketplace() -> None:
    url = "https://www.ebay.com/sch/i.html?_nkw=dock&_udlo=5&LH_PrefLoc=1"
    params = search_params(query(url), marketplace(url))
    assert params is not None
    assert params["filter"] == "price:[5],priceCurrency:USD,itemLocationCountry:US"


@pytest.mark.parametrize(
    "extra",
    [
        "&LH_Sold=1",
        "&LH_Complete=1",
        "&_ssn=someseller",
        "&LH_FS=1",
        "&_sop=2",
        "&LH_ItemCondition=3",
        "&LH_PrefLoc=3",
        "&LH_TitleDesc=1",
        "&LH_BIN=yes",
        "&_udlo=cheap",
        "&_pgn=0",
        "&_pgn=500",
        "&_sacat=abc",
        "&_sop=15&_sop=16",
    ],
)
def test_unmapped_search_stays_on_the_session_path(extra: str) -> None:
    assert search_params(query(SEARCH + extra), "EBAY_GB") is None
    keys = Keys()
    http = FakeFetcher("http")
    route = routes.load(keys)["ebay"]
    result = asyncio.run(route.run(context(SEARCH + extra, fetcher=http, fetcher_id=http.id)))
    assert result.status == "failed"
    assert http.calls == [] and keys.reads == []


def test_filtered_second_page_sends_browse_params_and_counts_from_offset() -> None:
    url = SEARCH + "&_sop=15&LH_BIN=1&LH_ItemCondition=3000&_pgn=2&_trksid=p1"
    expected = (
        f"{BROWSE}/item_summary/search?q=usb+c+docking+station&limit=50&offset=50"
        "&sort=price&filter=buyingOptions%3A%7BFIXED_PRICE%7D%2CconditionIds%3A%7B3000%7D"
    )

    def reply(link: str) -> EngineReply:
        if link == expected:
            return api_reply(link, REPLAY["search"])
        return replay(link)

    http = FakeFetcher("http", reply=reply)
    route = routes.load(Keys())["ebay"]
    result = asyncio.run(route.run(context(url, fetcher=http, fetcher_id=http.id)))
    assert http.calls == [OAUTH_ENDPOINT, expected]
    assert result.status == "partial"
    assert "Showing results 51 to 53 of 12330." in result.markdown
    assert "sort=price" in result.markdown and "conditionIds:{3000}" in result.markdown


def test_failed_key_read_is_retried_after_the_window() -> None:
    class FlakyKeys(Keys):
        def run_op(self, args: list[str]) -> bytes:
            if not self.reads:
                self.reads.append(args)
                raise OpError("op timed out")
            return super().run_op(args)

    keys = FlakyKeys()
    http = FakeFetcher("http", reply=replay)
    now = 0.0
    api = EbayApi(keys, clock=lambda: now)
    ctx = context(ITEM, fetcher=http, fetcher_id=http.id)

    async def read() -> None:
        nonlocal now
        failed = await api.run(ctx, "287815071898", None, "")
        assert failed.status == "failed"
        assert "retry in 300 s" in failed.reason
        now = 299.0
        assert (await api.run(ctx, "287815071898", None, "")).status == "failed"
        assert len(keys.reads) == 1
        now = 300.0
        assert (await api.run(ctx, "287815071898", None, "")).status == "ok"

    asyncio.run(read())
    assert len(keys.reads) == 2
