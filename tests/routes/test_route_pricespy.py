"""PriceSpy product pages from made-up pages with the real state structure."""

import json

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.paths import resolve
from frankenweb.routes.pricespy import PriceSpyRoute

URL = "https://pricespy.co.uk/product.php?p=1234567"
SHOP = "$90:props:children:0:props:offerRows:0:shop"


def offer(price: float, **fields: object) -> dict[str, object]:
    return {
        "clickoutUrl": "https://pricespy.co.uk/go-to-shop/1/offer/made-up",
        "price": {"amount": price, "currency": "GBP"},
        "originalPrice": {"amount": price, "currency": "GBP"},
        "name": "Made-up lamp",
        "condition": "New",
        "conditionGrade": "Unknown",
        "isPaidMembership": False,
        "stockStatus": "InStock",
        "shipping": {"nodes": [{"price": {"amount": 3.5, "currency": "GBP"}}]},
        "shop": {"name": "Sample Shop"},
        **fields,
    }


def page(offers: object, *, key: str = "offerRows") -> str:
    state = f'90:["$","div",null,{{"{key}":{json.dumps(offers)},"trackingScope":"Product"}}]\n'
    half = len(state) // 2  # the stream is cut at any place
    pushes = "".join(
        f"<script>self.__next_f.push([1,{json.dumps(part)}])</script>"
        for part in (state[:half], state[half:])
    )
    return (
        "<html><head><title>Made-up lamp - Price from £10</title></head><body><main>"
        "<h1><span>Made-up lamp</span></h1><div><h2>Compare prices and shops</h2>"
        "<p>Only this shop is visible</p></div><div><h2>Product information</h2>"
        f"<p>{'The made-up lamp lights a made-up room. ' * 20}</p></div></main>"
        f"{pushes}</body></html>"
    )


def fetch(html: str, url: str = URL, status: int = 200, final: str = URL) -> dict:
    paths = resolve()
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=EngineReply(
            "ok" if status == 200 else "blocked", status, final, "text/html", html=html
        ),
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
    return json.loads(response.json()["blocks"][0])


def test_every_offer_is_a_row_with_its_shop_resolved() -> None:
    envelope = fetch(
        page(
            [
                offer(10, condition="Used", conditionGrade="Good"),
                offer(1250, shop=SHOP, originalPrice={"amount": 1300, "currency": "GBP"}),
                offer(
                    30,
                    shop={"name": "Other Shop"},
                    stockStatus="OutOfStock",
                    isPaidMembership=True,
                    shipping="$undefined",
                    name="$$5 lamp",
                ),
            ]
        )
    )
    assert envelope["status"] == "ok"
    assert envelope["engine"]["step"] == "route:pricespy"
    facts, table = envelope["blocks"]
    link = "https://pricespy.co.uk/go-to-shop/1/offer/made-up"
    assert table["rows"] == [
        ["Sample Shop", "£10.00", "", "£3.50", "Used, Good", "In stock", "Made-up lamp", link],
        [
            "Sample Shop",
            "£1,250.00",
            "£1,300.00",
            "£3.50",
            "New",
            "In stock",
            "Made-up lamp",
            link,
        ],
        ["Other Shop", "£30.00 (members)", "", "", "New", "Out of stock", "$5 lamp", link],
    ]
    # The used item is cheaper, and the price block says that it does not count it.
    assert facts["price"] == {"amount": 30.0, "currency": "GBP", "condition": "New"}
    assert (facts["seller"], facts["availability"]) == ("Other Shop", "Out of stock")
    assert facts["prices"] == "lowest price of a new item"
    assert "lights a made-up room" in envelope["markdown"]
    assert "Only this shop is visible" not in envelope["markdown"]


def test_only_used_offers_say_so() -> None:
    envelope = fetch(page([offer(10, condition="Used")]))
    assert envelope["blocks"][0]["price"]["condition"] == "Used"
    assert envelope["blocks"][0]["prices"] == "lowest price, no shop lists a new item"


def test_a_product_without_offers_is_not_an_error() -> None:
    envelope = fetch(page([]))
    assert envelope["status"] == "ok"
    assert "PriceSpy lists no offers for this product." in envelope["markdown"]


@pytest.mark.parametrize(
    "html",
    [
        page([], key="renamed"),
        page([offer(10, shop="$90:props:gone")]),
        page([{**offer(10), "price": "$undefined"}]),
        page("$91"),
    ],
)
def test_offers_that_cannot_be_read_are_left_to_the_chain(html: str) -> None:
    envelope = fetch(html)
    route, step = envelope["tiers_tried"][:2]
    assert route == "route:pricespy: error (PriceSpy offers could not be read)"
    assert step.startswith("http: ")
    assert not any(block["type"] == "table" for block in envelope["blocks"])


def test_a_refused_page_is_blocked() -> None:
    assert fetch("<html><body>Access denied</body></html>", status=403)["status"] == "blocked"


@pytest.mark.parametrize(
    ("url", "target"),
    [
        (URL, URL),
        ("https://www.pricespy.co.uk/product.php?p=1234567", URL),
        ("https://pricespy.co.uk/home/lamps/made-up-lamp--p1234567", URL),
        ("https://pricespy.co.uk/product.php?p=x", None),
        ("https://pricespy.co.uk/product.php", None),
        ("https://pricespy.co.uk/c/lamps", None),
        ("https://example.com/product.php?p=1234567", None),
    ],
)
def test_product_addresses_are_the_route_target(url: str, target: str | None) -> None:
    assert PriceSpyRoute().target(url) == target
    if target:
        site = chains.load(resolve(), use_local=False, env={}).site_for(url)
        assert site is not None and site.route == "pricespy"
