import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from patchright.sync_api import Error, sync_playwright
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import Captured, EngineReply, PageWait
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.paths import resolve
from frankenweb.routes.hetzner import _DEDICATED_CARDS

_CLOUD = "https://www.hetzner.com/cloud/"
_DEDICATED = "https://www.hetzner.com/dedicated-rootserver/"
_FIXTURES = Path(__file__).with_name("fixtures") / "hetzner"
_CATALOG = "https://www.hetzner.com/_resources/app/data/app/live_data_en_EUR.json"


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


def _cloud_reply(url: str) -> EngineReply:
    filename = url.rstrip("/").rsplit("/", 1)[-1] + ".html"
    return EngineReply("ok", 200, url, html=(_FIXTURES / filename).read_text())


def test_hetzner_cloud_reads_all_three_families() -> None:
    browser = FakeBrowser("patchright-stealth", reply=_cloud_reply)
    fetcher = FakeFetcher("scrapling-http")
    envelope = _fetch(_CLOUD, browser, fetcher)
    assert fetcher.calls == []
    assert envelope["status"] == "ok"
    assert envelope["blocks"][0]["columns"][-1] == "Availability"
    rows = envelope["blocks"][0]["rows"]
    assert len(rows) == 26
    assert all(all(row) for row in rows)
    by_name = {row[0]: row[1:] for row in rows}
    assert by_name["CPX02"] == [
        "Regular Performance",
        "1 AMD",
        "1 GB",
        "20 GB NVMe",
        "20 TB (HEL1)",
        "€ 5.49 per month, excl. VAT",
        "Available",
    ]
    assert by_name["CX23"][-2:] == ["€ 5.99 per month, excl. VAT", "Currently not available"]
    assert by_name["CCX13"][-2] == "€ 36.99 per month, excl. VAT"
    assert by_name["CPX11"][-3] == "1 TB (HIL), 1 TB (ASH)"


def test_hetzner_cloud_reports_partial_when_a_family_fails() -> None:
    def reply(url: str) -> EngineReply:
        if url == _CLOUD + "general-purpose/":
            return EngineReply("blocked", 403, url)
        return _cloud_reply(url)

    envelope = _fetch(_CLOUD, FakeBrowser("patchright-stealth", reply=reply))
    assert envelope["status"] == "partial"
    assert len(envelope["blocks"][0]["rows"]) == 20


class _DedicatedPage:
    def __init__(self, price: str) -> None:
        self.price = price

    async def evaluate(self, script: str) -> list[list[str]]:
        assert "shadowRoot" in script
        return [["AX162-R", self.price]]


def test_hetzner_dedicated_catalog_prices_all_fifteen_plans() -> None:
    class Page:
        async def evaluate(self, script: str) -> list[list[str]]:
            return [["AX42", "€ 0.00"], ["EX63", "€ 0.00"]]

    capture = Captured(
        _CATALOG, 200, "application/json", (_FIXTURES / "dedicated-prices.json").read_bytes()
    )
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, _DEDICATED, captured=[capture]),
        page=Page(),
    )
    envelope = _fetch(_DEDICATED, browser)
    assert any(match.matches_url(_CATALOG) for match in browser.opts[0].capture)
    assert envelope["status"] == "ok"
    assert envelope["blocks"][0]["columns"] == [
        "Plan",
        "Starting monthly price (VAT basis not stated)",
        "Setup (VAT basis not stated)",
    ]
    rows = {name: (price, setup) for name, price, setup in envelope["blocks"][0]["rows"]}
    assert len(rows) == 15
    assert all(price for price, _ in rows.values())
    assert rows["AX42"] == ("€ 99.00", "€ 49.00")
    assert rows["GEX430"] == ("€ 3,599.00", "")


def test_hetzner_failed_selector_wait_falls_back_to_the_chain() -> None:
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("failed", None, _CLOUD, error="TimeoutError"),
    )
    overview = "Compare cloud servers with flexible configurations and storage. " * 12
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=EngineReply("ok", 200, _CLOUD, "text/markdown", markdown=overview),
    )

    envelope = _fetch(_CLOUD, browser, fetcher)

    assert browser.calls == [_CLOUD]
    assert browser.opts[0].wait == PageWait(selector=".matrix-card-group", selector_timeout_ms=5000)
    assert fetcher.calls == [_CLOUD]
    assert envelope["status"] == "ok"
    assert envelope["engine"]["id"] == "scrapling-http"


@pytest.mark.parametrize(
    ("price", "expected", "status"),
    [("€ 70.00", "€ 70.00", "ok"), ("", "", "partial"), ("€ 0.00", "", "partial")],
)
def test_hetzner_dedicated_only_reports_prices_obtained_from_browser(
    price: str, expected: str, status: str
) -> None:
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, _DEDICATED),
        page=_DedicatedPage(price),
    )
    envelope = _fetch(_DEDICATED, browser)
    assert envelope["status"] == status
    assert envelope["blocks"][0]["rows"] == [["AX162-R", expected]]


@pytest.mark.host
def test_hetzner_dedicated_reads_monthly_shadow_prices() -> None:
    fixture = Path(__file__).with_name("fixtures") / "hetzner" / "dedicated.html"
    with sync_playwright() as driver:
        try:
            browser = driver.chromium.launch(headless=True)
        except Error as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            pytest.skip("Patchright Chromium is not installed")
        try:
            page = browser.new_page()
            page.goto("data:text/html;charset=utf-8," + quote(fixture.read_text()))
            assert page.evaluate(_DEDICATED_CARDS) == [
                ["AX42", "€ 99.00"],
                ["EX63", "€ 149.00"],
                ["GEX45", "€ 0.00"],
            ]
            page.locator(".product-name-sf").first.evaluate(
                "(node) => node.textContent = 'AX162-R'"
            )
            assert page.evaluate(_DEDICATED_CARDS)[0] == ["AX162-R", "€ 99.00"]
        finally:
            browser.close()
