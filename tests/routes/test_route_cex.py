import json
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.paths import resolve
from frankenweb.routes.cex import _cards

_CEX = "https://uk.webuy.com/search/?stext=DGX+Spark"
_API = "https://wss2.cex.uk.webuy.io/v3/boxes?q=DGX+Spark"


def _fetch(url: str, *engines: FakeBrowser | FakeFetcher) -> dict[str, Any]:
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
          <a href="/product-detail?id=sample&amp;queryID=tracking"><img alt="Example PC, A"></a>
        </div></div>
        <p>£1,200.00</p><p>In stock online</p><p>We buy for cash £780</p>
      </div></div>
    </div></div>
    """
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("ok", 200, _CEX, html=source))
    envelope = _fetch(_CEX.replace("/?", "?"), browser)
    assert browser.calls == [_CEX]
    assert envelope["engine"]["step"] == "route:cex-search"
    assert envelope["status"] == "ok"
    assert envelope["blocks"][0]["rows"] == [
        [
            "Example PC, A",
            "A",
            "£1,200.00",
            "In stock online",
            "https://uk.webuy.com/product-detail?id=sample",
        ],
    ]


def test_cex_keeps_verified_sell_prices_from_related_search_cards() -> None:
    fixture = Path(__file__).with_name("fixtures") / "cex" / "dgx-spark.html"
    assert [row[2] for row in _cards(fixture.read_text())] == ["£18.00", "£22.00"]


def test_cex_excludes_product_title_amounts_and_cash_quotes() -> None:
    source = """
    <div class="search-product-card">
      <a href="/product-detail?id=example">Cash Register with £50 Display</a>
      <p>£23.00 cash</p>
      <p>Voucher £30.00</p>
    </div>
    """
    assert _cards(source)[0][2] == ""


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
