"""Offline evidence and fallback through the normal read chain."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_recovery import URL, app, reply

from frankenweb import chains, extraction, routes
from frankenweb.engines.base import EngineContext
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.engines.trafilatura import MainContent
from frankenweb.paths import Paths


@pytest.mark.parametrize(
    ("kind", "heading", "rendered", "expected"),
    [
        ("NewsArticle", False, "<article><h1>Garden guide</h1><p>{body}</p></article>", "ok"),
        ("NewsArticle", True, "<article><h1>Garden guide</h1><p>{body}</p></article>", "ok"),
        ("Product", True, "<h1>Garden guide</h1><p>{body}</p>", "partial"),
        ("DiscussionForumPosting", True, "<h1>Garden guide</h1><p>{body}</p>", "partial"),
    ],
)
def test_known_scripted_shell_still_renders(
    paths: Paths, kind: str, heading: bool, rendered: str, expected: str
) -> None:
    data = json.dumps({"@type": kind, "name": "Garden guide", "url": URL})
    metadata = f'<script type="application/ld+json">{data}</script>'
    shell = (
        metadata
        + ("<h1>Garden guide</h1>" if heading else "")
        + '<div id="app"></div><script src="/app.js"></script>'
        + "<script>void 0;</script>" * 50
    )
    body = "Plant native shrubs near the pond to shelter nesting birds. " * 24
    final = reply(metadata + rendered.format(body=body))
    driver = FakeBrowser("browser", reply=final)
    router, source = app(paths, reply(shell))
    router.slots["browser"] = chains.Slot(driver, "free")
    env, result = asyncio.run(router.fetch(URL, timeout_s=5))
    assert source.calls == driver.calls == [URL]
    assert result.step == "browser" and result.status == expected
    assert "nesting birds" in env["markdown"]


def items(count: int) -> str:
    return (
        "<h1>Catalogue</h1><ul>"
        + "".join(
            f'<li><a href="/items/{i}">Garden tools for seasonal planting {i}</a></li>'
            for i in range(count)
        )
        + "</ul>"
    )


def test_thin_listing_uses_the_configured_browser(paths: Paths) -> None:
    driver = FakeBrowser("browser", reply=reply(items(40)))
    router, source = app(paths, reply(items(2)))
    router.slots["browser"] = chains.Slot(driver, "free")
    env, result = asyncio.run(router.fetch(URL, timeout_s=5))
    assert source.calls == driver.calls == [URL]
    assert result.status == "ok" and result.step == "browser"
    assert len(env["extraction"]["fields"]["entries"]["value"]) == 40


@pytest.mark.parametrize("rendered", [False, True])
@pytest.mark.parametrize("step", ["browser", "stealth"])
def test_loading_shell_uses_configured_fetcher_renderer(
    paths: Paths, rendered: bool, step: str
) -> None:
    shell = "<main><h1>Garden guide</h1><div aria-busy='true'>Loading...</div></main>"
    body = "Plant native shrubs near the pond to shelter nesting birds. " * 24
    full = f"<main><article><h1>Garden guide</h1><p>{body}</p></article></main>"
    driver = FakeFetcher(step, reply=reply(full if rendered else shell))
    router, source = app(paths, reply(shell))
    assert router.chains is not None
    router.chains.steps[step] = replace(router.chains.steps[step], engines=(step,))
    router.slots[step] = chains.Slot(driver, "free")
    env, result = asyncio.run(router.fetch(URL, timeout_s=5))
    assert source.calls == driver.calls == [URL]
    if rendered:
        assert result.step == step
        assert result.status == "ok" and "nesting birds" in env["markdown"]
    else:
        assert result.status != "ok" and "Loading..." in env["markdown"]


@pytest.mark.parametrize("banner", ["header", 'div role="banner"'])
@pytest.mark.parametrize("kind", ["listing", "resource", "access_barrier"])
def test_header_password_form_checks_primary_content(paths: Paths, banner: str, kind: str) -> None:
    form = (
        f"<{banner}><form><label>Log in</label><input type='password'></form></{banner.split()[0]}>"
    )
    content = {
        "listing": items(30),
        "resource": (
            "<h1>Garden plans</h1><table><caption>Files</caption>"
            "<tr><td><a href='/plans/base.stl'>base.stl</a></td></tr></table>"
        ),
        "access_barrier": "<h1>Sign in</h1>",
    }
    router, source = app(paths, reply(form + content[kind]))
    env, result = asyncio.run(router.fetch(URL))
    assert source.calls == [URL]
    assert env["extraction"]["kind"] == kind
    if kind == "access_barrier":
        assert result.status == "blocked" and not env["markdown"]
    else:
        assert result.status == "ok" and env["markdown"]


OFFER = {"@type": "Offer", "price": "25.50", "priceCurrency": "GBP"}


@pytest.mark.parametrize(
    ("sku", "offers", "variant", "price_state", "price"),
    [
        ("base", [OFFER], "base", "present", "25.50"),
        ("", OFFER, None, "present", "25.50"),
        ("", [OFFER, OFFER], None, "present", "25.50"),
        ("", [OFFER, {**OFFER, "price": 25.5}], None, "present", "25.50"),
        ("", [OFFER, {**OFFER, "price": "39"}], None, "conflicting", None),
        ("", [OFFER, {**OFFER, "priceCurrency": "EUR"}], None, "missing", None),
        ("", [OFFER, {"@type": "Offer"}], None, "missing", None),
        ("base", {**OFFER, "sku": "other"}, "base", "missing", None),
        (
            "base",
            [{**OFFER, "sku": "base"}, {**OFFER, "price": "39", "sku": "other"}],
            "base",
            "present",
            "25.50",
        ),
        (
            "",
            {"@type": "AggregateOffer", "price": "25.50", "lowPrice": "10", "highPrice": "40"},
            None,
            "missing",
            None,
        ),
    ],
)
def test_structured_offer_evidence_requires_unambiguous_values(
    sku: str, offers: object, variant: str | None, price_state: str, price: str | None
) -> None:
    metadata = json.dumps({"@type": "Product", "name": "Garden shed", "sku": sku, "offers": offers})
    page = (
        f'<script type="application/ld+json">{metadata}</script>'
        "<main><h1>Garden shed</h1><p>Natural finish.</p></main>"
    )
    fields = extraction.inspect_html(page, URL, extraction.Intent()).fields
    assert fields["variant"].value == variant
    assert fields["price"].state == price_state and fields["price"].value == price
    if price_state == "present":
        assert fields["currency"].value == "GBP"


def test_discontinued_laptops_direct_uses_product_body(paths: Paths) -> None:
    url = (
        "https://www.laptopsdirect.co.uk/hp-zgx-nano-g1n-ai-nvidia-gb10-128gb-ram-1tb"
        "-ssd-no-os-mini-workstation-pc-cz9k1et/version.asp"
    )
    html = (
        Path(__file__).parent / "fixtures/extraction/laptops-direct-discontinued.html"
    ).read_text()
    router, _ = app(paths, reply(html, url))
    router.main_content = MainContent(EngineContext("trafilatura", "test"))
    envelope, result = asyncio.run(router.fetch(url, timeout_s=5))
    assert result.status == "partial", (result.warnings, result.attempts)
    assert "HP ZGX Nano G1n" in envelope["markdown"]
    assert "128GB RAM 1TB SSD" in envelope["markdown"]
    assert "This product is no longer available." in envelope["markdown"]
    assert "Maximum Storage Duration" not in envelope["markdown"]
    assert "4455.97" not in json.dumps(envelope)
    assert envelope["extraction"]["fields"]["price"]["state"] == "unavailable"


def test_toyota_search_emits_linked_priced_products(paths: Paths) -> None:
    url = "https://toyotadirectparts.co.uk/?s=oil+filter&post_type=product"
    final = "https://toyotadirectparts.co.uk/shop/?s=oil%20filter"
    html = (Path(__file__).parent / "fixtures/extraction/toyota-search-results.html").read_text()
    router, _ = app(paths, reply(html, final))
    envelope, result = asyncio.run(router.fetch(url, timeout_s=5))
    assert result.status == "ok"
    assert (
        "[Toyota Oil Filter](https://toyotadirectparts.co.uk/product/toyota-oil-filter/)"
        in envelope["markdown"]
    )
    assert "£13.74" in envelope["markdown"]
    assert "In stock" in envelope["markdown"]
    assert "£25.81" in envelope["markdown"]
    assert "Available on backorder" in envelope["markdown"]
    assert len(envelope["extraction"]["fields"]["entries"]["value"]) == 2


@pytest.mark.parametrize("empty", [True, False])
def test_toyota_search_distinguishes_empty_from_unloaded(paths: Paths, empty: bool) -> None:
    url = "https://toyotadirectparts.co.uk/?s=86130-76632&post_type=product"
    final = "https://toyotadirectparts.co.uk/shop/?s=86130-76632"
    classes = "search-no-results post-type-archive-product woocommerce" if empty else "search"
    html = f"<html><body class='{classes}'><p>Delivery and opening hours</p></body></html>"
    page = replace(reply("", final), html=html)
    router, _ = app(paths, page)
    router.slots["browser"] = chains.Slot(FakeBrowser("browser", reply=page), "free")
    envelope, result = asyncio.run(router.fetch(url, timeout_s=5))
    if empty:
        assert result.status == "ok"
        assert envelope["markdown"] == "No products matched your search."
        assert envelope["extraction"]["fields"]["entries"]["value"] == []
    else:
        assert result.status == "partial", (result.warnings, result.attempts)
        assert any("Toyota product search results did not load" in note for note in result.warnings)


@pytest.mark.parametrize("host", ["drive.co.uk", "www.drive.co.uk"])
def test_drive_referral_reads_the_linked_notice(paths: Paths, host: str) -> None:
    url = f"https://{host}/?from=hj"
    dest = "https://drive.co.uk/looking-for-honestjohn-welcome-to-drive"
    html = (Path(__file__).parent / "fixtures/extraction/drive-honest-john.html").read_text()
    router, source = app(paths, reply("", url), shipped=True)
    browser = FakeBrowser("patchright-stealth", reply=replace(reply("", dest), html=html))
    router.slots[browser.id] = chains.Slot(browser, "free")
    router.routes = routes.load()
    envelope, result = asyncio.run(router.fetch(url, timeout_s=5))
    assert browser.calls == [dest]
    assert not source.calls
    assert result.step == "route:drive-honest-john"
    assert result.status == "ok"
    assert result.final_url == dest
    assert "Honest John has moved to Drive" in envelope["title"]
    for path in ("/cars/reviews", "/guides", "/cars/used"):
        assert f"(https://drive.co.uk{path})" in envelope["markdown"]
