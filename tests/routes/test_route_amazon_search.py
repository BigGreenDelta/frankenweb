import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.paths import resolve

URL = "https://www.amazon.co.uk/s?k=sample+query&page=2"
FIXTURES = Path(__file__).with_name("fixtures") / "amazon-search"


@pytest.mark.parametrize(
    ("name", "count", "organic_count", "samples"),
    [
        (
            "lunyee-3018",
            "18 results",
            18,
            [
                ("B0HCP1Q3YS", "LUNYEE 3018 Pro Ultra", "£449.74"),
                ("B0DWW79Q9S", "CNC MDF Spoilboard", "£30.18"),
                ("B0G4MDB99Q", "LUNYEE 3020 Nova", "£1,146.63"),
            ],
        ),
        (
            "lunyee-3018-pro-max",
            "1-48 of 102 results",
            48,
            [
                ("B07G55SNZW", "Genmitsu CNC 3018-PRO", "£229.99"),
                ("B0B2P7X46G", "RATTMMOTOR CNC Router Machine 3018 Pro", "£155.99"),
                ("B08HPN1MGP", "RATTMMOTOR 3 Axis CNC Router 3018 Pro GRBL", "£145.99"),
            ],
        ),
        (
            "lunyee-3018-pro-max-laser",
            "3 results",
            3,
            [
                ("B0HCP1Q3YS", "LUNYEE 3018 Pro Ultra", "£449.74"),
                ("B0DWW79Q9S", "CNC MDF Spoilboard", "£30.18"),
                ("B0CVVHCWC9", "CNC 3018 Laser Module Kit", "£159.99"),
            ],
        ),
    ],
)
def test_search_route_reads_captured_cards(
    name: str, count: str, organic_count: int, samples: list[tuple[str, str, str]]
) -> None:
    url = f"https://www.amazon.co.uk/s?k={name.replace('-', '+')}"
    envelope, browser = fetch((FIXTURES / f"{name}.html").read_text(encoding="utf-8"), url)
    assert browser.calls == [url]
    assert envelope["engine"]["step"] == "route:amazon-search"
    assert envelope["status"] == "ok"
    assert envelope["title"] == f"Amazon search results ({count})"
    assert "prices a logged-out shopper sees" in envelope["markdown"]
    links, table = envelope["blocks"]
    rows = table["rows"]
    assert len(rows) == organic_count + 12
    assert sum(row[-1] == "Yes" for row in rows) == 12
    assert links["items"] == [{"text": row[0], "href": row[1]} for row in rows]
    organic = {row[1]: row for row in rows if not row[-1]}
    for asin, title, price in samples:
        row = organic[f"https://www.amazon.co.uk/dp/{asin}"]
        assert row[0].startswith(title)
        assert row[2] == price
        assert row[3].endswith("out of 5 stars")
        assert row[4].replace(",", "").isdigit()


def test_captured_sponsored_title_and_delivery() -> None:
    envelope, _ = fetch((FIXTURES / "lunyee-3018.html").read_text(encoding="utf-8"))
    assert envelope["blocks"][1]["rows"][0] == [
        'FoxAlien XE-Ultra 8080 CNC Router Machine 33"x33"x4.72" Working Area',
        "https://www.amazon.co.uk/dp/B0FJ88LMG5",
        "£1,599.00",
        "4.3 out of 5 stars",
        "33",
        "FREE delivery Mon 21 Dec Arrives before Christmas",
        "Yes",
    ]


def test_search_rows_put_the_brand_heading_before_the_title() -> None:
    envelope, _ = fetch((FIXTURES / "brand-heading.html").read_text(encoding="utf-8"))
    links, table = envelope["blocks"]
    titles = [
        "Acme A1 Cordless Vacuum, 40 min",
        "Acme B2 Stick Vacuum",
        "ACME C3 Handheld Vacuum",
        "Spare Brush Head for Sample Vacuums",
    ]
    assert [row[0] for row in table["rows"]] == titles
    assert [item["text"] for item in links["items"]] == titles
    assert [row[-1] for row in table["rows"]] == ["", "Yes", "", "Yes"]


def test_search_route_skips_list_price_and_brand_rail() -> None:
    html = """
    <h1 class="s-breadcrumb"><span>17-32 of 92 results</span> for sample query</h1>
    <div class="s-main-slot">
      <div data-component-type="s-search-result" data-asin="B000000001">
        <h2>Sample item</h2>
        <span class="a-price" data-a-strike="true"><span class="a-offscreen">£50.00</span></span>
        <span class="a-price"><span class="a-offscreen">£30.18</span></span>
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
            "",
            "",
            "",
            "",
        ]
    ]


def test_search_without_cards_reports_an_error() -> None:
    envelope, browser = fetch("<footer>Cookie notice</footer>")
    assert browser.calls == [URL]
    assert envelope["status"] == "error"
    assert "amazon-search: Amazon returned no search cards" in envelope["warnings"]


def fetch(html: str, url: str = URL) -> tuple[dict, FakeBrowser]:
    paths = resolve()
    browser = FakeBrowser("patchright-stealth", reply=EngineReply("ok", 200, url, html=html))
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
        response = client.post("/v0/fetch", json={"url": url, "format": "json"})
    assert response.status_code == 200
    return json.loads(response.json()["blocks"][0]), browser
