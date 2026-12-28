"""Public MakerWorld reads from reduced, anonymised page and feed responses."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from public_app import authenticated
from starlette.testclient import TestClient
from test_core import PAGE, REPO_ROOT, _core
from test_payloads import doc

from frankenweb import chains, routes
from frankenweb.cache import Cache
from frankenweb.chains import RequestOpts
from frankenweb.engines.base import BrowserOpts, Captured, EngineReply, Health, PageAction
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.envelope.convert import Converted
from frankenweb.envelope.types import ImageItem, Images, LinkItem, Links, Table
from frankenweb.paths import Paths
from frankenweb.routes.base import RouteContext, RouteResult
from frankenweb.routes.makerworld import MakerWorldRoute

FIXTURES = Path(__file__).parent / "fixtures" / "makerworld"
MODEL = "https://makerworld.com/en/models/123-test-clamp"
FEED = "https://makerworld.com/api/v1/comment-service/commentandrating?designId=123"


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class Browser:
    id = "playwright-page"
    version = "test"
    caps = frozenset({"response_capture"})

    def __init__(self, props: dict[str, Any], captured: list[Captured]) -> None:
        self.props = props
        self.captured = captured

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def health(self) -> Health:
        return Health(True)

    async def run_page(
        self, url: str, opts: BrowserOpts, action: PageAction | None = None
    ) -> EngineReply:
        assert opts.cookies is None
        if url == MODEL:
            assert opts.capture_ms and opts.capture[0].matches_url(FEED)
        data = json.dumps({"props": {"pageProps": self.props}})
        html = f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'
        return EngineReply("ok", 200, url, html=html, captured=self.captured)


def read(url: str, props: dict[str, Any], feed: str = "") -> RouteResult:
    captured = (
        [Captured(feed, 200, "application/json", (FIXTURES / "reviews.json").read_bytes())]
        if feed
        else []
    )
    browser = Browser(props, captured)
    ctx = RouteContext(url, 15, RequestOpts(), browser=browser, browser_id=browser.id)
    return asyncio.run(MakerWorldRoute().run(ctx))


def test_reviews() -> None:
    result = read(MODEL, fixture("model"), FEED)
    assert result.status == "ok"
    assert "4.91/5 (97 ratings)" in result.markdown
    assert "Reviews & Ratings (161)" in result.markdown
    assert "Comments 53 | Ratings 108" in result.markdown
    assert "10 of 134 feed entries" in result.markdown
    assert "Reader 0 | 2025-01-01 | Fits well." in result.markdown
    assert "Reader 1 | 2025-01-01 | 5/5 stars | Fits well." in result.markdown


@pytest.mark.parametrize("feed", ["", FEED + "4", FEED.replace("makerworld.com", "example.org")])
def test_missing_or_unrelated_feed(feed: str) -> None:
    result = read(MODEL, fixture("model"), feed)
    assert result.status == "partial" and result.no_cache
    assert "Reader" not in result.markdown
    assert "161" in result.markdown


def test_unrated_model() -> None:
    props = fixture("model")
    props["commentAndInstRatingCount"] = 0
    props["design"]["instances"] = []
    result = read(MODEL, props)
    assert result.status == "ok"
    assert "No ratings" in result.markdown


SEARCH = "https://makerworld.com/en/search/models?keyword=pcb+clamp"


def test_search() -> None:
    result = read(SEARCH, fixture("search"))
    assert result.status == "ok"
    assert "[Test clamp](https://makerworld.com/en/models/123)" in result.markdown
    assert "Designer A" in result.markdown
    assert "Likes 408 | Collections 1879 | Downloads 584 | Prints 76" in result.markdown


@pytest.mark.parametrize("props", [{}, {"designs": [], "total": 10}, {"designs": None, "total": 0}])
def test_search_failed(props: dict[str, Any]) -> None:
    result = read(SEARCH, props)
    assert result.status == "final" and "did not load" in result.reason


def test_empty_search() -> None:
    result = read(SEARCH, {"designs": [], "total": 0})
    assert result.status == "ok" and "No matching models" in result.markdown


def test_model_keeps_converted_blocks() -> None:
    blocks = (
        Images([ImageItem("https://example.org/clamp.png")]),
        Links([LinkItem("Instructions", "https://example.org/guide")]),
        Table(columns=["Size"], rows=[["Small"]]),
    )

    async def convert(html: str, url: str) -> Converted:
        return Converted("Clamp", "Description", blocks=blocks)

    browser = Browser(fixture("model"), [])
    ctx = RouteContext(MODEL, 15, RequestOpts(), browser=browser, convert=convert)
    result = asyncio.run(MakerWorldRoute().run(ctx))
    assert result.blocks == list(blocks)


def test_model_fallback_warns_and_retries(paths: Paths) -> None:
    browser = FakeBrowser("playwright-page")
    http = FakeFetcher(
        "scrapling-http", reply=EngineReply("ok", 200, MODEL, "text/html", html=PAGE)
    )
    router, recorder = _core(paths, http)
    router.slots[browser.id] = chains.Slot(browser, "free")
    router.chains = chains.load(replace(paths, defaults=REPO_ROOT), env={})
    router.routes = routes.load()
    router.cache = Cache(paths.cache, router.chains)
    try:
        with TestClient(authenticated(router)) as web:
            for _ in range(2):
                response = web.post("/v0/fetch", json={"url": MODEL, "format": "json"})
                result = doc(response.json()["blocks"][0])
                assert result["status"] == "ok"
                assert "MakerWorld reviews did not load." in result["warnings"]
        assert browser.calls == http.calls == [MODEL, MODEL]
    finally:
        recorder.close()


def test_reviews_show_captured_replies_and_count_missing_ones() -> None:
    text = read(MODEL, fixture("model"), FEED).markdown
    assert "  - Reader A | Which size?" in text
    assert "  - Reader B | Thanks!" in text
    assert "  - 2 replies not shown" in text
    assert text.count("1 reply not shown") == 1


def test_search_reports_displayed_and_total_results() -> None:
    props = fixture("search")
    props["designs"] *= 20
    props["total"] = 1416
    assert "Showing 20 of 1416 results" in read(SEARCH, props).markdown


def test_search_labels_combined_count() -> None:
    assert "Comments and ratings 34" in read(SEARCH, fixture("search")).markdown


def test_slow_model_page_keeps_the_review_warning(paths: Paths) -> None:
    class Slow(FakeBrowser):
        async def run_page(
            self, url: str, opts: BrowserOpts, action: PageAction | None = None
        ) -> EngineReply:
            await asyncio.sleep(opts.timeout_s)
            return EngineReply("failed", None, url, error="TimeoutError")

    browser = Slow("playwright-page")
    http = FakeFetcher(
        "scrapling-http", reply=EngineReply("ok", 200, MODEL, "text/html", html=PAGE)
    )
    router, recorder = _core(paths, http)
    router.slots[browser.id] = chains.Slot(browser, "free")
    router.chains = chains.load(replace(paths, defaults=REPO_ROOT), env={})
    router.routes = routes.load()
    try:
        _, result = asyncio.run(router.fetch_envelope(MODEL, 2, [], RequestOpts()))
        assert result.status == "ok" and result.no_cache
        assert "MakerWorld reviews did not load." in result.warnings
    finally:
        recorder.close()
