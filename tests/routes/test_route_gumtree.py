"""Gumtree search results from made-up pages with the real state structure."""

import json
from html import escape
from typing import Literal
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.paths import resolve
from frankenweb.routes.gumtree import GumtreeSearchRoute

URL = "https://www.gumtree.com/uk/srpsearch+made+up+lamp"
PATH = "/uk/srpsearch+made+up+lamp"


def ad(number: int, price: str = "£10.00", **fields: object) -> dict[str, object]:
    return {
        "id": number,
        "title": f"Made-up lamp {number}",
        "price": price,
        "path": f"/p/lamps/made-up-lamp-{number}/{number}",
        "location": "Sampleford, Testshire",
        "postedDate": "2 days ago",
        "featured": False,
        **fields,
    }


def page(
    ads: list[dict[str, object]],
    total: int,
    *,
    current: int = 1,
    pages: int = 1,
    nearby: int = 0,
    shown: str = "",
) -> str:
    state = {
        "resultsPage": {
            "searchResultAbundance": total,
            "searchAds": ads,
            "nearbyAds": {"ads": [ad(900 + n) for n in range(nearby)]},
            "adsPagination": {
                "pagePath": PATH + "/page{PAGE}",
                "numberOfPages": pages,
                "currentPage": current,
            },
        }
    }
    cards = "".join(
        f'<div data-q="search-result"><a data-q="search-result-anchor" '
        f'href="{escape(str(item["path"]))}">{item["title"]}</a>'
        f'<div data-q="tile-price"><style>.a{{color:red}}</style><span>{shown}</span></div></div>'
        for item in ads
    )
    return (
        "<html><head><title>Made-up results</title></head><body>"
        '<nav><a href="/for-sale">For Sale</a><a href="/pets">Pets</a></nav>'
        f"<h1>{total} ads</h1>{cards}"
        f'<script>window.clientData = "{quote(json.dumps(state))}";</script></body></html>'
    )


def fetch(
    html: str, url: str = URL, status: int = 200, final: str = ""
) -> tuple[dict, FakeFetcher]:
    paths = resolve()
    kind: Literal["ok", "blocked", "not_found"] = (
        "ok" if status == 200 else "not_found" if status == 404 else "blocked"
    )
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=EngineReply(kind, status, final or url, "text/html", html=html),
    )
    router = core.Core(
        paths,
        "test",
        core.TokenHolder(),
        None,
        chains=chains.load(paths, use_local=False, env={}),
        routes=routes.load(),
        slots={fetcher.id: chains.Slot(fetcher, "free")},
    )
    with TestClient(core.make_app(router, admin=True)) as client:
        response = client.post("/v0/fetch", json={"url": url, "format": "json"})
    assert response.status_code == 200
    return json.loads(response.json()["blocks"][0]), fetcher


def test_every_ad_is_a_row_with_the_total_and_the_next_page() -> None:
    ads = [ad(1, featured=True), ad(2, "£1,250.00"), ad(1)]
    envelope, fetcher = fetch(page(ads, 1234, pages=50))
    assert fetcher.calls == [URL]
    assert envelope["engine"]["step"] == "route:gumtree-search"
    assert envelope["status"] == "ok"
    assert envelope["title"] == "Gumtree search results (1,234 ads)"
    assert f"Page 1 of 50. Next page: https://www.gumtree.com{PATH}/page2" in envelope["markdown"]
    links, table = envelope["blocks"]
    assert table["columns"] == ["Title", "Link", "Price", "Place", "Posted", "Featured"]
    first = "https://www.gumtree.com/p/lamps/made-up-lamp-1/1"
    assert table["rows"] == [
        ["Made-up lamp 1", first, "£10.00", "Sampleford, Testshire", "2 days ago", "Yes"],
        [
            "Made-up lamp 2",
            "https://www.gumtree.com/p/lamps/made-up-lamp-2/2",
            "£1,250.00",
            "Sampleford, Testshire",
            "2 days ago",
            "",
        ],
    ]
    assert [item["href"] for item in links["items"]] == [row[1] for row in table["rows"]]
    assert "/pets" not in envelope["markdown"]


@pytest.mark.parametrize(
    ("price", "shown", "expected"),
    [
        ("£0.00", "FREE", "FREE"),
        ("", "FREE", "FREE"),
        ("", "Please contact", "Please contact"),
        ("", "", "Not shown"),
    ],
)
def test_a_price_without_an_amount_stays_clear(price: str, shown: str, expected: str) -> None:
    envelope, _ = fetch(page([ad(1, price)], 1, shown=shown))
    assert envelope["blocks"][1]["rows"][0][2] == expected
    assert "Next page" not in envelope["markdown"]


def test_a_job_shows_its_pay() -> None:
    pay = [{"key": "salary_text", "value": "\u00a315 - \u00a316 per hour"}]
    envelope, _ = fetch(page([ad(1, "", attributes=pay)], 1, shown="Please contact"))
    assert envelope["blocks"][1]["rows"][0][2] == "\u00a315 - \u00a316 per hour"


def test_a_price_without_vat_says_so() -> None:
    vat = [{"key": "vat", "value": "No VAT"}]
    envelope, _ = fetch(page([ad(1, attributes=vat)], 1))
    assert envelope["blocks"][1]["rows"][0][2] == "\u00a310.00 (No VAT)"


def test_a_lone_surrogate_in_a_title_is_replaced() -> None:
    html = page([ad(1, title="Lamp \ud800")], 1).replace("\ud800", "")
    envelope, _ = fetch(html)
    assert envelope["status"] == "ok"
    assert envelope["blocks"][1]["rows"][0][0] == "Lamp ?"


def test_a_uk_wide_category_is_a_table() -> None:
    url = "https://www.gumtree.com/for-sale/home-garden"
    envelope, _ = fetch(page([ad(1)], 1), url)
    assert envelope["engine"]["step"] == "route:gumtree-search"
    assert len(envelope["blocks"][1]["rows"]) == 1


def test_a_section_page_that_is_not_a_list_goes_to_the_chain() -> None:
    url = "https://www.gumtree.com/for-sale/home-garden"
    envelope, fetcher = fetch("<html><body><h1>Made-up guide</h1></body></html>", url)
    assert fetcher.calls == [url, url]
    assert "http:" in " ".join(envelope["tiers_tried"])


def test_a_section_address_that_is_not_there_is_not_found() -> None:
    url = "https://www.gumtree.com/jobs/gone"
    envelope, fetcher = fetch("<html><body><h1>Gone</h1></body></html>", url, status=404)
    assert fetcher.calls == [url, url]
    assert "Page not found (HTTP 404)" in envelope["warnings"]


def test_a_place_address_that_redirects_is_a_table() -> None:
    url = "https://www.gumtree.com/for-sale/kitchen-appliances/sampleford/lamp"
    final = "https://www.gumtree.com/for-sale/kitchen-appliances/uk/sampleford/srpsearch+lamp"
    envelope, fetcher = fetch(page([ad(1)], 1), url, final=final)
    assert fetcher.calls == [url]
    assert envelope["engine"]["step"] == "route:gumtree-search"
    assert envelope["status"] == "ok"
    assert len(envelope["blocks"][1]["rows"]) == 1


def test_no_results_does_not_list_ads_from_further_away() -> None:
    envelope, _ = fetch(page([], 0, nearby=3))
    assert envelope["status"] == "ok"
    assert "No results for this Gumtree search." in envelope["markdown"]
    assert "3 ads from further away" in envelope["markdown"]
    assert "Made-up lamp" not in envelope["markdown"]
    assert not envelope["blocks"]


@pytest.mark.parametrize(
    "html",
    [
        page([], 98),
        "<html><body><h1>98 ads</h1><p>" + "A cut-off description. " * 40 + "</p></body></html>",
        '<html><body><script>window.clientData = "%7B%7D";</script></body></html>',
        page([], 0).replace(
            quote('"searchResultAbundance": 0'), quote('"searchResultAbundance": 1e999')
        ),
    ],
)
def test_a_page_whose_ads_cannot_be_found_is_not_ok(html: str) -> None:
    envelope, _ = fetch(html)
    assert envelope["status"] == "error"
    assert "Gumtree search results could not be read" in json.dumps(envelope)


def test_a_refused_page_is_blocked() -> None:
    envelope, _ = fetch("<html><body>Access denied</body></html>", status=403)
    assert envelope["status"] == "blocked"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.gumtree.com/search?search_category=all&q=made+up+lamp",
        "https://gumtree.com/for-sale/kitchen-appliances/uk/made+up+lamp",
        "https://www.gumtree.com/for-sale/uk/sampleford/srpsearch+lamp",
        URL,
        "https://www.gumtree.com/for-sale/uk",
        "https://www.gumtree.com/for-sale/home-garden",
        "https://www.gumtree.com/cars-vans-motorbikes/cars/uk",
        "https://www.gumtree.com/jobs/uk",
    ],
)
def test_search_addresses_are_the_route_target(url: str) -> None:
    target = GumtreeSearchRoute().target(url)
    assert target is not None and target.startswith("https://www.gumtree.com/")


@pytest.mark.parametrize(
    "url",
    [
        "https://www.gumtree.com/",
        "https://www.gumtree.com/p/lamps/made-up-lamp-1/1",
        "https://www.gumtree.com/for-sale",
        "https://www.gumtree.com/info/safety",
        "https://example.com/uk/srpsearch+lamp",
    ],
)
def test_other_pages_are_left_to_the_chain(url: str) -> None:
    assert GumtreeSearchRoute().target(url) is None
