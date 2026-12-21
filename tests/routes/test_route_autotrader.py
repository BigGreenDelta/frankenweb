import json
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.envelope.render import block_markdown, from_json
from frankenweb.paths import resolve
from frankenweb.routes.autotrader import AutotraderRoute

FIXTURES = Path(__file__).with_name("fixtures") / "autotrader"
ORIGIN = "https://www.autotrader.co.uk"


def _fetch(ident: str) -> tuple[dict[str, Any], FakeBrowser]:
    url = f"{ORIGIN}/car-details/{ident}"
    source = (FIXTURES / f"{ident}.html").read_text(encoding="utf-8")
    paths = resolve()
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, url + "?calc-term=48", html=source)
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
    with TestClient(core.make_app(router, admin=True)) as client:
        response = client.post(
            "/v0/fetch", json={"url": url + "?utm_source=sample", "format": "json", "fresh": True}
        )
    assert response.status_code == 200
    return json.loads(response.json()["blocks"][0]), browser


@pytest.mark.parametrize(
    ("ident", "year", "mileage", "price", "seller", "price_rating", "equipment_count", "photos"),
    [
        (
            "202612098598614",
            "2015",
            "97,500 miles",
            "12,500",
            "Rowlands Motor Company",
            "Great price",
            103,
            57,
        ),
        (
            "202611107798042",
            "2017",
            "71,000 miles",
            "14,299",
            "CAR LUX",
            "Lower price",
            100,
            34,
        ),
    ],
)
def test_car_details_from_captured_page(
    ident: str,
    year: str,
    mileage: str,
    price: str,
    seller: str,
    price_rating: str,
    equipment_count: int,
    photos: int,
) -> None:
    envelope, browser = _fetch(ident)
    assert browser.calls == [f"{ORIGIN}/car-details/{ident}"]
    assert envelope["engine"]["step"] == "route:autotrader-car-details"
    assert envelope["status"] == "ok"
    assert envelope["title"] == f"{year} Lexus NX"
    markdown = envelope["markdown"]
    assert f"£{price}" in markdown
    assert f"- Mileage: {mileage}" in markdown
    assert "## Description\n\n[Seller description removed from fixture.]" in markdown
    assert "### Performance\n\n- 0-62mph: 9.2 seconds" in markdown
    assert "### Size and dimensions\n\n- Height: 1,645mm" in markdown
    equipment = markdown.split("### Equipment and features", 1)[1].split("## Running costs", 1)[0]
    assert "- 360 Panoramic View Camera" in equipment
    assert sum(line.startswith("- ") for line in equipment.splitlines()) == equipment_count
    assert "Full history check - 10 checks passed" in markdown
    assert "Never been written off: PASSED" in markdown
    assert "- Type: Dealer" in markdown
    assert price_rating in markdown

    facts, images = envelope["blocks"]
    assert facts["type"] == "product_facts"
    assert facts["price"] == {"amount": float(price.replace(",", "")), "currency": "GBP"}
    assert facts["seller"] == seller
    assert {
        "Make": "Lexus",
        "Model": "NX",
        "Year": year,
        "Mileage": mileage,
        "Engine": "2.5L",
        "Fuel type": "Petrol Hybrid",
        "Gearbox": "Automatic",
    }.items() <= facts["attributes"].items()
    assert len(facts["specifications"]["Performance"]) == 7
    assert len(facts["specifications"]["Size and dimensions"]) == 10
    assert facts["specifications"]["Size and dimensions"]["Length"] == "4,630mm"
    assert facts["specifications"]["Performance"]["Engine power"] == "194BHP"
    assert "| Length | 4,630mm |" in block_markdown(facts)
    assert images["type"] == "images"
    assert len(images["items"]) == photos
    assert all(
        image["src"].startswith("https://m.atcdn.co.uk/a/media/w600/") for image in images["items"]
    )
    assert len(from_json(envelope).blocks) == 2


def test_route_only_targets_uk_car_details() -> None:
    route = AutotraderRoute()
    assert route.target("https://autotrader.co.uk/car-details/123/") == f"{ORIGIN}/car-details/123"
    assert route.target(f"{ORIGIN}/car-search") is None
    assert route.target(f"{ORIGIN}/car-details/help") is None
    assert route.target("https://www.autotrader.co.uk.example.com/car-details/123") is None
