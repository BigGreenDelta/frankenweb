import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from lxml import html
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.paths import resolve
from frankenweb.routes.base import RouteContext, RouteResult
from frankenweb.routes.cex import CexSearchRoute, _cards

_CEX = "https://uk.webuy.com/search/?stext=DGX+Spark"
_API = "https://wss2.cex.uk.webuy.io/v3/boxes?q=DGX+Spark"
_FIXTURES = Path(__file__).with_name("fixtures") / "cex"


class SearchPage:
    def __init__(self) -> None:
        self.selectors: list[str] = []

    async def wait_for_selector(self, selector: str, *, timeout: int) -> None:
        assert timeout == 0
        self.selectors.append(selector)


class PendingSearchPage(SearchPage):
    async def wait_for_selector(self, selector: str, *, timeout: int) -> None:
        await super().wait_for_selector(selector, timeout=timeout)
        await asyncio.Future()


def _fetch(url: str, *engines: FakeBrowser | FakeFetcher) -> dict[str, Any]:
    for engine in engines:
        if isinstance(engine, FakeBrowser) and engine.page is None:
            engine.page = SearchPage()
    paths = resolve()
    router = core.Core(
        paths,
        "test",
        core.TokenHolder(),
        None,
        chains=chains.load(paths, use_local=False, env={}, browser_ids={"patchright-stealth"}),
        routes=routes.load(),
        slots={engine.id: chains.Slot(engine, "free") for engine in engines},
    )
    with TestClient(core.make_app(router, admin=True)) as client:
        response = client.post("/v0/fetch", json={"url": url, "format": "json", "fresh": True})
    assert response.status_code == 200
    return json.loads(response.json()["blocks"][0])


def test_cex_search_returns_cards_without_tracking_fields() -> None:
    # Public card structure observed on the search page. Values are synthetic.
    source = """
    <div class="search-product-card"><div class="cx-card cx-card-product vertical cx-card-animate">
      <div class="product-manage-grid-system"><div class="wrapper-box">
        <div class="thumbnail"><div class="card-img">
          <a href="/product-detail?id=sample&amp;queryID=tracking">
            <img alt="Example DGX Spark, A">
          </a>
        </div></div>
        <p>£1,200.00</p><p>In stock online</p><p>We buy for cash £780</p>
      </div></div>
    </div></div>
    <div class="search-product-card">
      <a href="/product-detail?id=related">Mario + Rabbids: Sparks of Hope</a>
      <p>£18.00</p>
    </div>
    """
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("ok", 200, _CEX, html=source))
    envelope = _fetch(_CEX.replace("/?", "?").replace("DGX+Spark", "dgx%20SPARK"), browser)
    assert browser.calls == [_CEX.replace("DGX+Spark", "dgx%20SPARK")]
    assert envelope["engine"]["step"] == "route:cex-search"
    assert envelope["status"] == "ok"
    assert envelope["blocks"][0]["columns"][-1] == "Matches query"
    assert envelope["blocks"][0]["rows"] == [
        [
            "Example DGX Spark, A",
            "A",
            "£1,200.00",
            "In stock online",
            "https://uk.webuy.com/product-detail?id=sample",
            "Yes",
        ],
        [
            "Mario + Rabbids: Sparks of Hope",
            "",
            "£18.00",
            "",
            "https://uk.webuy.com/product-detail?id=related",
            "No",
        ],
    ]


def test_cex_marks_no_matches_partial_and_keeps_related_prices() -> None:
    fixture = _FIXTURES / "dgx-spark.html"
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, _CEX, html=fixture.read_text())
    )
    envelope = _fetch(_CEX, browser)
    assert envelope["status"] == "partial"
    assert (
        "No CeX results match DGX Spark; the cards shown are related items" in envelope["warnings"]
    )
    assert [(row[2], row[-1]) for row in envelope["blocks"][0]["rows"]] == [
        ("£18.00", "No"),
        ("£22.00", "No"),
    ]


@pytest.mark.parametrize("query", ["iPhone%2013", "iphone13%20128%20GB"])
def test_cex_parses_rendered_iphone_cards(query: str) -> None:
    fixture = _FIXTURES / "iphone-13.html"
    url = _CEX.replace("DGX+Spark", query)
    page = SearchPage()
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, url, html=fixture.read_text()), page=page
    )
    envelope = _fetch(url, browser)
    assert envelope["status"] == "ok"
    assert page.selectors == [".search-product-card, .cx-no-results .page-heading"]
    assert "Blank Stock means CeX does not show stock" in envelope["blocks"][0]["caption"]
    rows = envelope["blocks"][0]["rows"]
    # The captured cards offer an add-to-cart button without a stock field.
    assert [row[:4] for row in rows] == [
        ["Apple iPhone 13 128GB Midnight, Unlocked B", "B", "£280.00", ""],
        ["Apple iPhone 13 128GB Pink, Unlocked B", "B", "£280.00", ""],
        ["Apple iPhone 13 128GB Blue, Unlocked C", "C", "£215.00", ""],
    ]
    assert [row[-1] for row in rows] == ["Yes", "Yes", "Yes"]


def test_cex_reports_a_confirmed_empty_search() -> None:
    url = _CEX.replace("DGX+Spark", "zzqvkwxjpt384701")
    source = (_FIXTURES / "no-results.html").read_text()
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("ok", 200, url, html=source))
    envelope = _fetch(url, browser)
    assert envelope["status"] == "ok"
    assert envelope["engine"]["step"] == "route:cex-search"
    assert "No CeX results match zzqvkwxjpt384701" in str(envelope)
    assert "did not load" not in str(envelope)


def test_cex_shell_warns_when_cards_do_not_load() -> None:
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, _CEX, html="<main>CeX search</main>"),
    )
    envelope = _fetch(_CEX, browser)
    assert envelope["status"] == "partial"
    assert envelope["engine"]["step"] == "route:cex-search"
    assert "CeX results did not load in time" in envelope["warnings"]


def test_cex_selector_timeout_still_reads_the_snapshot() -> None:
    page = PendingSearchPage()
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, _CEX, html="<main>CeX search</main>"),
        page=page,
    )
    ctx = RouteContext(_CEX, 0.6, chains.RequestOpts(), browser=browser, browser_id=browser.id)

    async def read() -> RouteResult:
        async with asyncio.timeout(ctx.timeout_s) as limit:
            ctx.limit = limit
            return await CexSearchRoute().run(ctx)

    result = asyncio.run(read())
    assert page.selectors
    assert result.status == "partial"
    assert result.warnings == ["CeX results did not load in time"]
    assert result.no_cache


def test_cex_page_failure_falls_back_to_the_chain() -> None:
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("failed", None, _CEX))
    overview = "Search CeX for used phones, electronics, games and accessories. " * 12
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=EngineReply("ok", 200, _CEX, "text/markdown", markdown=overview),
    )
    envelope = _fetch(_CEX, browser, fetcher)
    assert browser.calls == [_CEX]
    assert fetcher.calls == [_CEX]
    assert envelope["status"] == "ok"
    assert envelope["engine"]["id"] == "scrapling-http"


@pytest.mark.parametrize(
    ("prices", "expected"),
    [
        ("<p>£23.00 cash</p>", ""),
        ("<p><span>£23.00</span><span>cash</span></p>", ""),
        ("<p>£40.00</p><p><span>£23.00</span><span>cash</span></p>", "£40.00"),
        ("<p>£40.00</p><p>Cash £23.00</p>", "£40.00"),
    ],
)
def test_cex_excludes_product_title_amounts_and_cash_quotes(prices: str, expected: str) -> None:
    source = f"""
    <div class="search-product-card">
      <a href="/product-detail?id=example">Cash Register with £50 Display</a>
      {prices}
      <p>Voucher £30.00</p>
    </div>
    """
    assert _cards(html.fromstring(source))[0][2] == expected


def test_cex_api_reports_cloudflare_without_browser_retry() -> None:
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=EngineReply(
            "blocked",
            403,
            _API,
            "text/html",
            raw=b"<title>Attention Required! | Cloudflare</title>",
        ),
    )
    browser = FakeBrowser("patchright-stealth")
    envelope = _fetch(_API, fetcher, browser)
    assert envelope["status"] == "blocked"
    assert envelope["engine"]["step"] == "route:cex-search-api"
    assert "CeX search API blocked by Cloudflare (HTTP 403)" in " ".join(envelope["warnings"])
    assert fetcher.calls == [_API]
    assert not fetcher.opts[0].follow_redirects
    assert fetcher.opts[0].headers == {
        "Origin": "https://uk.webuy.com",
        "Referer": "https://uk.webuy.com/",
        "Accept": "application/json",
    }
    assert browser.calls == []
