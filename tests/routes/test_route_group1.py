import json
from pathlib import Path
from typing import Any

from lxml.html import fromstring
from starlette.testclient import TestClient

from frankenweb import chains, core, judge, routes
from frankenweb.engines.base import Captured, EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.convert import html_to_markdown
from frankenweb.paths import resolve

FIXTURES = Path(__file__).with_name("fixtures") / "group1"
ORIGIN = "https://www.group1auto.co.uk"
API = "https://prod.group1auto.co.uk"
SEARCH = (
    f"{ORIGIN}/used-cars/?isoffer=false&vehicletype=Car&stocktype=used"
    "&make=Lexus&SortBy=totalpriceasc"
)
LISTING = (
    f"{ORIGIN}/used-cars/lexus-rx-2.5-450h+-18.1kwh-takumi-suv-5dr-petrol-plug-in-hybrid"
    "-e-cvt-4wd-(292-ps)-504900/"
)
SEARCH_API = f"{API}/stock-search-service-api/stock/search"
LISTING_API = f"{API}/stock-service-api/stock/504900/application"


class SearchPage:
    def locator(self, selector: str) -> SearchPage:
        assert selector == 'main search-results search-results-item a[href^="/used-cars/"]'
        return self

    async def evaluate_all(self, script: str) -> list[list[str]]:
        assert "vehicle-name" in script
        html = (FIXTURES / "search-cards.html").read_text()
        return [[node.get("href"), node.text_content()] for node in fromstring(html).cssselect("a")]


def _fetch(
    url: str, browser: FakeBrowser, *, use_route: bool = True, http: FakeFetcher | None = None
) -> dict[str, Any]:
    paths = resolve()
    slots = {browser.id: chains.Slot(browser, "free")}
    if http is not None:
        slots[http.id] = chains.Slot(http, "free")
    router = core.Core(
        paths,
        "test",
        core.TokenHolder(),
        None,
        chains=chains.load(paths, use_local=False, env={}, browser_ids={browser.id}),
        routes=routes.load() if use_route else {},
        slots=slots,
    )
    with TestClient(core.make_app(router, admin=True)) as client:
        response = client.post("/v0/fetch", json={"url": url, "format": "json", "fresh": True})
    assert response.status_code == 200
    return json.loads(response.json()["blocks"][0])


def test_search_returns_live_vehicle_cards() -> None:
    stock = (FIXTURES / "search-stock.json").read_bytes()
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply(
            "ok",
            200,
            SEARCH,
            captured=[
                Captured(SEARCH_API, 200, "application/json", stock),
                Captured(
                    SEARCH_API.replace(API, "https://unrelated.example"),
                    200,
                    "application/json",
                    b'{"pager":{"totalCount":0},"results":[]}',
                ),
            ],
        ),
        page=SearchPage(),
    )
    result = _fetch(SEARCH, browser)
    assert browser.calls == [SEARCH]
    assert browser.opts[0].capture[0].matches_url(SEARCH_API)
    assert not browser.opts[0].capture[0].matches_url(SEARCH_API + "/other")
    assert result["status"] == "ok"
    assert result["engine"]["step"] == "route:group1-used-cars"
    assert "24 vehicles shown of 261 matches" in result["markdown"]
    links, table = result["blocks"]
    assert len(links["items"]) == len(table["rows"]) == 24
    first = table["rows"][0]
    assert first[0].startswith("Lexus RX 3.5 450h V6 Luxury")
    assert first[1:4] == ["£9,990", "89,937 miles", "2014"]
    assert first[-1] == links["items"][0]["href"]
    assert first[-1].startswith(f"{ORIGIN}/used-cars/lexus-rx-")
    assert first[-1].endswith("-505071/")
    assert table["rows"][1][1:4] == ["£10,995", "57,750 miles", "2016"]


def test_listing_returns_live_price_mileage_and_specs() -> None:
    stock = (FIXTURES / "listing-stock.json").read_bytes()
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply(
            "ok",
            200,
            LISTING,
            captured=[
                Captured(LISTING_API, 200, "application/json", stock),
            ],
        ),
    )
    result = _fetch(LISTING, browser)
    assert browser.calls == [LISTING]
    assert browser.opts[0].capture[0].matches_url(LISTING_API)
    assert result["status"] == "ok"
    assert result["engine"]["step"] == "route:group1-used-cars"
    assert "£66,350" in result["markdown"]
    assert "1,998 miles" in result["markdown"]
    facts = result["blocks"][0]
    assert facts["price"] == {"amount": 66350, "currency": "GBP"}
    assert facts["attributes"]["Mileage"] == "1,998 miles"
    assert facts["attributes"]["Fuel"] == "Petrol Plug-in Hybrid"
    assert facts["attributes"]["Gearbox"] == "Automatic"
    assert facts["specifications"]["Performance"]["Top Speed"] == "124"
    assert (
        facts["specifications"]["Electric Vehicle Data"][
            "WLTP - Pure Electric Range (miles) - Comb"
        ]
        == "42"
    )


def test_http_shell_escalates_when_the_generic_chain_runs() -> None:
    html = (FIXTURES / "listing-shell.html").read_text()
    converter = Converter(EngineContext("html-to-markdown", "test"))
    main = MainContent(EngineContext("trafilatura", "test"))
    assert not html_to_markdown(html, LISTING, main, converter).markdown.strip()
    # Keep testing the judge with a full-page conversion that includes the footer.
    md = converter.convert(html, LISTING)
    assert "Financial Conduct Authority" in md
    assert len(md) >= judge.DEFAULT_MIN_CHARS
    reply = EngineReply("ok", 200, LISTING, "text/html", html=html, markdown=md)
    assert judge.judge(reply, md, html, "http", judge.Thresholds()).kind == "shell"
    with_content = html.replace("</main>", "<h1>A loaded vehicle</h1></main>")
    assert judge.judge(reply, md, with_content, "http", judge.Thresholds()).kind == "ok"
    http = FakeFetcher("scrapling-http", reply=reply)
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, LISTING, "text/markdown", markdown="A vehicle listing. " * 50),
    )
    result = _fetch(LISTING, browser, use_route=False, http=http)
    assert browser.calls == http.calls == [LISTING]
    assert result["engine"]["step"] == "browser"
