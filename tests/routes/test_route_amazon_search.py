import json

from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.paths import resolve

URL = "https://www.amazon.co.uk/s?k=sample+query&page=2"


def test_search_route_reads_cards_before_generic_extraction() -> None:
    html = """
    <h1 class="s-breadcrumb"><span>17-32 of 92 results</span> for sample query</h1>
    <div class="s-main-slot">
      <div data-component-type="s-search-result" data-asin="B000000001">
        <h2>Sample item</h2>
        <span class="a-price" data-a-strike="true"><span class="a-offscreen">£50.00</span></span>
        <span class="a-price"><span class="a-offscreen">£30.18</span></span>
        <div data-cy="reviews-block">
          <span class="a-icon-alt">4.5 out of 5 stars</span>
          <a aria-label="1,250 ratings">1,250</a>
        </div>
        <div data-cy="delivery-recipe">FREE delivery <strong>Tomorrow</strong></div>
        <span aria-label="Sponsored"></span>
      </div>
      <aside data-component-type="sp-sponsored-result">
        <h2>Shop by brand</h2><a href="/dp/B000000002">Rail item</a>
      </aside>
    </div>
    <footer>Cookie notice</footer>
    """
    envelope, browser = fetch(html)
    assert browser.calls == [URL]
    assert envelope["engine"]["step"] == "route:amazon-search"
    assert envelope["status"] == "ok"
    assert "17-32 of 92 results" in envelope["title"]
    assert "prices a logged-out shopper sees" in envelope["markdown"]
    assert "Shop by brand" not in envelope["markdown"]
    assert "Cookie notice" not in envelope["markdown"]
    links, table = envelope["blocks"]
    assert links["items"] == [
        {"text": "Sample item", "href": "https://www.amazon.co.uk/dp/B000000001"}
    ]
    assert table["rows"] == [
        [
            "Sample item",
            "https://www.amazon.co.uk/dp/B000000001",
            "£30.18",
            "4.5 out of 5 stars",
            "1,250",
            "FREE delivery Tomorrow",
            "Yes",
        ]
    ]


def test_search_without_cards_reports_an_error() -> None:
    envelope, browser = fetch("<footer>Cookie notice</footer>")
    assert browser.calls == [URL]
    assert envelope["status"] == "error"
    assert "amazon-search: Amazon returned no search cards" in envelope["warnings"]


def fetch(html: str) -> tuple[dict, FakeBrowser]:
    paths = resolve()
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("ok", 200, URL, html=html))
    router = core.Core(
        paths,
        "test",
        core.TokenHolder(),
        None,
        chains=chains.load(paths, use_local=False, env={}, browser_ids={browser.id}),
        routes=routes.load(),
        slots={browser.id: chains.Slot(browser, "free")},
    )
    with TestClient(core.make_app(router, admin=True)) as client:
        response = client.post("/v0/fetch", json={"url": URL, "format": "json"})
    assert response.status_code == 200
    return json.loads(response.json()["blocks"][0]), browser
