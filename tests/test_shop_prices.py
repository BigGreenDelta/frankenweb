"""Prices that shop pages keep in their metadata or cards, from made-up pages."""

import asyncio
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.types import Price, ProductFacts, Table, VariantRow, Variants
from frankenweb.extraction import facts
from frankenweb.paths import resolve
from frankenweb.routes.base import Need, RouteContext, RouteResult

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


def shop_router(html: str, url: str, status: int = 200) -> tuple[core.Core, FakeBrowser]:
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
    return router, browser


def fetch(html: str, url: str, status: int = 200) -> tuple[dict, FakeBrowser]:
    router, browser = shop_router(html, url, status)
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


@pytest.mark.parametrize("query", ["?size=small", ""])
def test_the_selected_offer_supplies_price_and_stock(query: str) -> None:
    other = product(url="?size=large", sku="L", price=39, availability="InStock")
    chosen = product(url="?size=small", sku="S", price="24.50", availability="OutOfStock")
    data = {
        **product(),
        "url": SHOP,
        "sku": "S" if not query else "",
        "offers": [other["offers"], chosen["offers"]],
    }
    html = page(ld(data), TEXT)
    envelope, _ = fetch(html, SHOP + query)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"] == {"amount": 24.5, "currency": "GBP"}
    assert facts["availability"] == "Out of stock"
    assert envelope["extraction"]["fields"]["variant"]["value"] == "S"
    router, _ = shop_router(html, SHOP + query)
    with TestClient(core.make_app(router, admin=True)) as client:
        response = client.post("/v0/fetch", json={"url": SHOP + query, "format": "markdown"})
        md = response.json()["blocks"][0]
    assert "24.5" in md and "GBP" in md and "Out of stock" in md


@pytest.mark.parametrize(
    ("target", "other"), [(SHOP, "?size=small"), (SHOP + "/other", "?size=large")]
)
def test_offer_url_must_be_unique_and_belong_to_this_product(target: str, other: str) -> None:
    data = {
        **product(),
        "url": target,
        "offers": [
            product(url=other, price=39)["offers"],
            product(url="?size=small", price=24)["offers"],
        ],
    }
    envelope, _ = fetch(page(ld(data), TEXT), SHOP + "?size=small")
    assert not blocks(envelope, "product_facts")


@pytest.mark.parametrize("query", ["?size=large", "?size=large&utm=1"])
def test_requested_offer_overrides_the_default_product_sku(query: str) -> None:
    data = {
        **product(),
        "sku": "S",
        "offers": [
            product(sku="S", url="?size=small", price=20, availability="InStock")["offers"],
            product(sku="L", url="?size=large", price=39, availability="OutOfStock")["offers"],
        ],
    }
    envelope, _ = fetch(page(ld(data), TEXT), SHOP + query)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"] == {"amount": 39, "currency": "GBP"}
    assert facts["availability"] == "Out of stock"
    fields = envelope["extraction"]["fields"]
    assert fields["price"]["value"] == "39"
    assert fields["variant"]["value"] == "L"


@pytest.mark.parametrize("with_urls", [False, True])
def test_a_query_cannot_fall_back_to_the_default_sku(with_urls: bool) -> None:
    small = {"url": "?size=small"} if with_urls else {}
    large = {"url": "?size=large"} if with_urls else {}
    data = {
        **product(),
        "sku": "S",
        "offers": [
            product(sku="S", price=20, availability="InStock", **small)["offers"],
            product(sku="L", price=39, availability="OutOfStock", **large)["offers"],
        ],
    }
    query = "?size=large&color=red" if with_urls else "?size=large"
    envelope, _ = fetch(page(ld(data), TEXT), SHOP + query)
    assert not blocks(envelope, "product_facts")
    assert envelope["extraction"]["fields"]["price"]["value"] is None


def test_a_query_keeps_a_single_offer_without_a_url() -> None:
    data = product(sku="S", price=20, availability="InStock")
    data["offers"] = [data["offers"]]
    envelope, _ = fetch(page(ld(data), TEXT), SHOP + "?gclid=1")
    assert envelope["status"] == "ok"
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"] == {"amount": 20, "currency": "GBP"}
    assert facts["availability"] == "In stock"
    assert envelope["extraction"]["fields"]["price"]["value"] == "20"


def test_an_offer_without_a_url_makes_the_match_ambiguous() -> None:
    data = {
        **product(),
        "offers": [product(url=SHOP, price=20)["offers"], product(price=39)["offers"]],
    }
    envelope, _ = fetch(page(ld(data), TEXT), SHOP)
    assert not blocks(envelope, "product_facts")
    assert envelope["extraction"]["fields"]["price"]["state"] == "conflicting"


def test_the_product_url_can_bind_one_offer_but_cannot_override_a_different_url() -> None:
    url = SHOP + "?size=large"
    data = {**product(price=39, availability="OutOfStock"), "url": url}
    envelope, _ = fetch(page(ld(data), TEXT), url)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"]["amount"] == 39 and facts["availability"] == "Out of stock"
    other = {**product(url="?size=small", availability="InStock"), "url": url}
    envelope, _ = fetch(page(ld(other), TEXT), url)
    assert not blocks(envelope, "product_facts")


@pytest.mark.parametrize("query", ["", "?product=lamp"])
def test_an_aggregate_offer_says_that_its_price_is_the_lowest(query: str) -> None:
    url = {"url": SHOP + query} if query else {}
    data = product(**{"@type": "AggregateOffer", "lowPrice": 10, "highPrice": 20}, **url)
    envelope, _ = fetch(page(ld(data), TEXT), SHOP + query)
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


@pytest.mark.parametrize(
    ("page_sku", "product_sku", "offer_sku"), [("B", "A", None), ("B", None, "A"), ("", "P", "C")]
)
def test_a_price_of_an_uncertain_variant_is_left_out(
    page_sku: str, product_sku: str | None, offer_sku: str | None
) -> None:
    data = {**product(price="25", sku=offer_sku), "sku": product_sku}
    meta = f'<meta itemprop="sku" content="{page_sku}">' if page_sku else ""
    envelope, _ = fetch(page(meta, ld(data), TEXT), SHOP)
    assert envelope["extraction"]["fields"]["price"]["state"] == "missing"
    assert not blocks(envelope, "product_facts")


def test_an_odd_variant_price_does_not_lose_the_page() -> None:
    data = {**product(price="25"), "hasVariant": [product("v", price="1.299.00")]}
    envelope, _ = fetch(page(ld(data), TEXT), SHOP)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"]["amount"] == 25


@pytest.mark.parametrize(
    ("condition", "shown"),
    [("UsedCondition", "Used"), ("RefurbishedCondition", "Refurbished"), ("NewCondition", None)],
)
def test_an_item_that_is_not_new_says_so(condition: str, shown: str | None) -> None:
    data = product(price="25", itemCondition=f"https://schema.org/{condition}")
    envelope, _ = fetch(page(ld(data), TEXT), SHOP)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"].get("condition") == shown
    listed = {"@type": "ItemList", "itemListElement": [data]}
    envelope, _ = fetch(page(ld(listed), TEXT, heading="Lamps"), SHOP)
    (table,) = blocks(envelope, "table")
    assert table["rows"][0][1] == ("25.00 GBP" if shown is None else f"25.00 GBP ({shown})")


HALF = "\ud83d"  # the first half of an emoji: json.dumps writes it as an escape


@pytest.mark.parametrize(
    "data",
    [
        {"@type": "ItemList", "itemListElement": [product(f"{HALF} | x", price=5)]},
        product(price=5, availability=f"https://schema.org/InStock{HALF}"),
        {**product(price=5), "sku": f"77{HALF}"},
    ],
)
def test_half_an_emoji_in_the_metadata_does_not_lose_the_page(data: object) -> None:
    router, _ = shop_router(page(ld(data), TEXT), SHOP)
    with TestClient(core.make_app(router, admin=True)) as client:
        for form in ("json", "markdown"):
            response = client.post("/v0/fetch", json={"url": SHOP, "format": form})
            assert response.status_code == 200
            assert "made-up room" in response.json()["blocks"][0]


def test_no_route_can_put_half_an_emoji_or_a_number_without_a_value_in_the_answer() -> None:
    url = "https://pricespy.co.uk/product.php?p=1234567"

    class Route:
        name = "pricespy"
        needs: frozenset[Need] = frozenset({"fetcher"})

        def target(self, url: str) -> str | None:
            return url

        async def run(self, ctx: RouteContext) -> RouteResult:
            bad = Price(float("nan"), "GBP")
            return RouteResult(
                "ok",
                ctx.fetcher_id,
                title=HALF,
                markdown=f"A made-up lamp {HALF}",
                blocks=[
                    ProductFacts(bad, float("inf"), HALF),
                    Variants(["Size"], [VariantRow({"Size": HALF}, price=bad)]),
                    Table(HALF, ["Shop"], [[HALF]]),
                ],
                warnings=[HALF],
                evidence=facts(identity=HALF),
            )

    router, _ = shop_router("", url)
    router.routes = {"pricespy": Route()}
    asked = {"url": url, "intent": {"kind": "product"}}
    with TestClient(core.make_app(router, admin=True)) as client:
        assert client.post("/v0/fetch", json={**asked, "format": "markdown"}).status_code == 200
        response = client.post("/v0/fetch", json={**asked, "format": "json"})
    assert response.status_code == 200
    envelope = json.loads(response.json()["blocks"][0])
    assert envelope["markdown"] == "A made-up lamp ?"
    product_facts, variants, table = envelope["blocks"]
    assert product_facts["price"] is None and product_facts["rating"] is None
    assert variants["rows"][0]["price"] is None
    assert table["rows"] == [["?"]]
    fields = envelope["extraction"]["fields"]
    assert fields["price"]["state"] == fields["rating"]["state"] == "missing"


@pytest.mark.parametrize(("price", "given"), [("2.39", False), ("9.99", True)])
def test_a_list_that_the_text_already_prices_is_not_given_twice(price: str, given: bool) -> None:
    grid = Path(__file__).parent / "fixtures" / "extraction" / "scandi-category.html"
    listed = [
        product("Leksands Original - Rye Crispbread 200g", price=price),
        product("Wasa Husman - Traditional Rye Crispbread 260g", price=2.59),
    ]
    data = {"@type": "ItemList", "itemListElement": listed}
    envelope, _ = fetch(grid.read_text().replace("</body>", f"{ld(data)}</body>"), SHOP)
    assert "£2.39" in envelope["markdown"]
    assert bool(blocks(envelope, "table")) == given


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


@pytest.mark.parametrize("repeats", [1, 50])
def test_rendered_listing_precedes_a_modal_advert(repeats: int) -> None:
    router, browser = shop_router('<div id="app"></div><script src="/app.js"></script>', SHOP)
    html = (
        "<html><body><main><h1>Green lamp</h1><div>125 RUB</div>"
        "<div>Example town</div><div>Working bulb included</div>"
        '<a href="/shop">Lamp shop</a><time>31 December</time></main>'
        '<div role="dialog" aria-modal="true"><p>Watch a film tonight. '
        + "Choose a film. " * repeats
        + "</p></div></body></html>"
    )
    browser.reply = EngineReply("ok", 200, SHOP, "text/html", html=html)
    result, _ = asyncio.run(router.fetch(SHOP, timeout_s=5))
    assert browser.calls == [SHOP]
    text = result["markdown"]
    listing, advert, _ = text.partition("Watch a film tonight.")
    assert advert
    for field in (
        "Green lamp",
        "125 RUB",
        "Example town",
        "Working bulb included",
        "Lamp shop",
        "31 December",
    ):
        assert field in listing


def _youla_page(route: str = "product", published: bool = True) -> str:
    state = {
        "data": {"currentRouteName": route, "routeParams": {"productId": "123"}},
        "entities": {
            "products": [
                {"id": "456", "name": "Unrelated lamp"},
                {
                    "id": "123",
                    "url": "/city/lamp-123",
                    "isPublished": published,
                    "name": "Green lamp",
                    "description": "Working <bulb> included",
                    "price": 12345,
                    "owner": {"name": "Lamp shop", "settings": "not public"},
                    "location": {"description": "Example town", "address": "private location"},
                    "datePublished": {"timestamp": 86300, "offset": 3600},
                    "attributes": [{"slug": "sostojanie_general", "rawValue": "Used"}],
                },
            ]
        },
    }
    return (
        f"<script>window.__YOULA_STATE__ = {json.dumps(state)}; window.more = 1;</script>"
        '<div id="app"></div>'
    )


def test_youla_listing_is_in_the_script_while_only_a_banner_has_rendered() -> None:
    url = "https://youla.ru/city/lamp-123"
    shell = _youla_page()
    router, browser = shop_router(shell, url)
    banner = "<p>Watch a film tonight. " + "Choose a film. " * 50 + "</p>"
    browser.reply = EngineReply("ok", 200, url, "text/html", html=page(shell, banner))
    result, _ = asyncio.run(router.fetch(url, timeout_s=5))
    assert browser.calls == [url]
    text = result["markdown"]
    for part in (
        "Green lamp",
        "123.45 RUB",
        "Working &lt;bulb&gt; included",
        "Used",
        "Lamp shop",
        "Example town",
        "1970-01-02",
        "Watch a film tonight",
    ):
        assert part in text
    assert all(part not in text for part in ("Unrelated lamp", "not public", "private location"))


def test_youla_keeps_search_results_and_ignores_other_or_invalid_listing_data() -> None:
    from frankenweb.routes.youla import listing_details

    url = "https://youla.ru/city/lamp-123"
    search = "https://youla.ru/city?q=lamp"
    assert (
        fetch(page(_youla_page("search"), TEXT), search)[0]["markdown"]
        == fetch(page(TEXT), search)[0]["markdown"]
    )
    assert not listing_details(_youla_page(), search, "")
    assert not listing_details(_youla_page("search"), url, "")
    assert not listing_details(_youla_page(published=False), url, "")
    assert not listing_details(_youla_page(), url.replace("youla.ru", "example.org"), "")
    assert not listing_details(_youla_page().replace('"123"', '"789"'), url, "")
    assert not listing_details("<script>window.__YOULA_STATE__ = {</script>", url, "")
    assert "Lamp shop" not in listing_details(_youla_page(), url, "Seller: Lamp shop")
