"""Offline Browse API replay with scrubbed UK responses and a variation group."""

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest
from routefakes import HERE, REPO, context

from frankenweb import cache, chains, core, routes
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.types import Images, Table
from frankenweb.paths import Paths
from frankenweb.routes.ebay_api import BROWSE, OAUTH_ENDPOINT, EbayApi
from frankenweb.secrets import TokenHolder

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
        self.set(b"fake-service-account")
        self.reads: list[list[str]] = []

    def run_op(self, args: list[str]) -> bytes:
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
    assert keys.reads == [
        ["item", "get", "eBay API (frankenweb)", "--vault", "web-sessions", "--format", "json"]
    ]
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
            assert (await api.run(ctx, "287815071898", "", "")).status == "ok"
        assert http.calls.count(OAUTH_ENDPOINT) == 2
        assert len(keys.reads) == 1
        keys.set(b"replacement-service-account")
        assert (await api.run(ctx, "287815071898", "", "")).status == "ok"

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
    assert "USB-C dock." in result.markdown and "noise" not in result.markdown
    assert isinstance(images := result.blocks[-1], Images)
    assert len(images.items) == 3
    assert http.calls[-1] == GROUP
    assert http.opts[-1].headers["X-EBAY-C-MARKETPLACE-ID"] == (
        "EBAY_US" if url == US_ITEM else "EBAY_GB"
    )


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
