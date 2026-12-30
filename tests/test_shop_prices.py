"""Prices that shop pages keep in their metadata or cards, from made-up pages."""

import asyncio
import json

import pytest

from frankenweb import chains, core
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.paths import resolve

SHOP = "https://shop.example/lamp"
DYSON = "https://www.dyson.co.uk/vacuum-cleaners/made-up/all"
TEXT = f"<p>{'A made-up lamp for a made-up room. ' * 30}</p>"


def ld(data: object) -> str:
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def page(*parts: str, heading: str = "Made-up lamp") -> str:
    body = "".join(parts)
    return (
        f"<html><head><title>{heading}</title></head>"
        f"<body><main><h1>{heading}</h1>{body}</main></body></html>"
    )


def product(name: str = "Made-up lamp", **offer: object) -> dict[str, object]:
    offers = {"@type": "Offer", "priceCurrency": "GBP", **offer}
    return {"@type": "Product", "name": name, "offers": offers}


def fetch(html: str, url: str, status: int = 200) -> tuple[dict, FakeBrowser]:
    paths = resolve()
    reply = EngineReply("ok" if status == 200 else "blocked", status, url, "text/html", html=html)
    source = FakeFetcher("scrapling-http", reply=reply)
    browser = FakeBrowser("patchright-stealth", reply=reply)
    router = core.Core(
        paths,
        "test",
        core.TokenHolder(),
        None,
        fetchers=[source],
        main_content=MainContent(EngineContext("trafilatura", "2.4.0")),
        converter=Converter(EngineContext("html-to-markdown", "4.0.3")),
        chains=chains.load(paths, use_local=False, env={}),
        slots={
            source.id: chains.Slot(source, "free"),
            browser.id: chains.Slot(browser, "free"),
        },
    )
    envelope, _ = asyncio.run(router.fetch(url, timeout_s=5))
    return envelope, browser


def blocks(envelope: dict, kind: str) -> list[dict]:
    return [block for block in envelope["blocks"] if block["type"] == kind]


def test_a_product_page_gives_the_price_and_stock_of_its_metadata() -> None:
    data = product(price="24.50", sku="77", availability="https://schema.org/InStock")
    envelope, _ = fetch(page(ld(data), TEXT), SHOP)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"] == {"amount": 24.5, "currency": "GBP"}
    assert facts["availability"] == "In stock"
    assert envelope["extraction"]["fields"]["variant"]["value"] == "77"
    assert envelope["status"] == "ok"


def test_an_aggregate_offer_says_that_its_price_is_the_lowest() -> None:
    data = product(**{"@type": "AggregateOffer", "lowPrice": 10, "highPrice": 20})
    envelope, _ = fetch(page(ld(data), TEXT), SHOP)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"]["amount"] == 10
    assert facts["prices"] == "the lowest price the page states for its offers"


def test_a_discontinued_product_says_so_without_a_price() -> None:
    data = product(availability="https://schema.org/Discontinued")
    envelope, _ = fetch(page(ld(data), TEXT), SHOP)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"] is None and facts["availability"] == "Discontinued"
    assert envelope["extraction"]["fields"]["price"]["state"] == "unavailable"
    assert envelope["extraction"]["fields"]["currency"]["value"] == "GBP"


@pytest.mark.parametrize("price", ["0", "1.299,00", "call us", None])
def test_a_price_that_is_not_a_plain_amount_is_left_out(price: object) -> None:
    envelope, _ = fetch(page(ld(product(price=price)), TEXT), SHOP)
    assert not blocks(envelope, "product_facts")


def test_another_products_metadata_is_not_the_pages_price() -> None:
    envelope, _ = fetch(page(ld(product("A different chair", price="5")), TEXT), SHOP)
    assert not blocks(envelope, "product_facts")


def test_a_priced_item_list_becomes_a_table() -> None:
    low = {"@type": "AggregateOffer", "lowPrice": 7, "highPrice": 9, "priceCurrency": "EUR"}
    entries = [
        {**product("Lamp one", price=5), "url": "/one"},
        {"@type": "ListItem", "url": "/two", "item": {**product("Lamp two"), "offers": low}},
        {"@type": "ListItem", "url": "/three"},
    ]
    data = {"@type": "ItemList", "itemListElement": entries}
    envelope, _ = fetch(page(ld(data), TEXT, heading="Lamps"), SHOP)
    (table,) = blocks(envelope, "table")
    assert table["columns"] == ["Product", "Price", "Was", "Stock", "Link"]
    assert table["rows"] == [
        ["Lamp one", "5.00 GBP", "", "", "https://shop.example/one"],
        ["Lamp two", "from 7.00 EUR", "", "", "https://shop.example/two"],
    ]
    # On a product page the same list names other products.
    envelope, _ = fetch(page(ld(product(price=1)), ld(data), TEXT), SHOP)
    assert not blocks(envelope, "table")


def test_metadata_nested_too_deep_does_not_lose_the_page() -> None:
    deep = f'<script type="application/ld+json">{{"ItemList": {"[" * 100_000}</script>'
    envelope, _ = fetch(page(deep, TEXT), SHOP)
    assert envelope["status"] == "ok" and "made-up room" in envelope["markdown"]


def card(name: str, price: str, *, was: str = "", stock: str = "") -> str:
    old = f'<div data-was-price="Was {was}">Was {was}</div>' if was else ""
    message = f'<div class="trade-up-item__stock-message">{stock}</div>' if stock else ""
    button = "" if stock else '<button class="button js-add-to-basket-button">Add</button>'
    return (
        f'<div class="trade-up-item js-trade-up-item"><a href="#">Play</a>'
        f'<h3 class="trade-up-item__name js-trade-up-item-name">{name} </h3>{message}{old}'
        f'<div data-product-price="{price}">{price}</div>{button}'
        f'<a class="button trade-up-item__button" href="/made-up/{name[-1]}">See details</a></div>'
    )


def test_dyson_models_have_old_prices_and_sold_out_models() -> None:
    listed = {"@type": "ItemList", "itemListElement": [product("Model 1", price="100")]}
    html = page(
        TEXT,
        card("Model 1", "£100.00", was="£150.00"),
        card("Model 2", "£1,200.00", stock="Out of stock."),
        ld(listed),
        heading="All models",
    )
    envelope, browser = fetch(html, DYSON)
    (table,) = blocks(envelope, "table")
    base = "https://www.dyson.co.uk/made-up/"
    assert table["rows"] == [
        ["Model 1", "£100.00", "£150.00", "In stock", f"{base}1"],
        ["Model 2", "£1,200.00", "", "Out of stock", f"{base}2"],
    ]
    assert envelope["status"] == "ok" and browser.calls == []


@pytest.mark.parametrize("filled", [False, True])
def test_a_dyson_list_that_is_loaded_later_is_not_ok(filled: bool) -> None:
    results = "<ul><li>Model 1</li></ul>" if filled else " "
    html = page(
        TEXT,
        '<div data-product-search-url="https://api.example/search"></div>'
        f'<div class="js-product-listing-results">{results}</div>',
    )
    envelope, browser = fetch(html, DYSON)
    assert envelope["status"] == ("ok" if filled else "partial")
    assert filled or "is loaded later and is missing here" in " ".join(envelope["warnings"])
    assert browser.calls == []


def test_a_dyson_block_stays_blocked() -> None:
    envelope, browser = fetch("<h1>Sorry, you have been blocked</h1>", DYSON, status=403)
    assert envelope["status"] == "blocked"
    assert browser.calls == []
