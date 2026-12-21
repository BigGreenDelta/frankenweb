import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from patchright.sync_api import Error, sync_playwright
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.paths import resolve
from frankenweb.routes.hetzner import _DEDICATED_CARDS

_CLOUD = "https://www.hetzner.com/cloud/"
_DEDICATED = "https://www.hetzner.com/dedicated-rootserver/"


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


def test_hetzner_cloud_captures_monthly_prices_instead_of_overview_only() -> None:
    path = Path(__file__).with_name("fixtures") / "hetzner" / "cloud.html"
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, _CLOUD, html=path.read_text())
    )
    fetcher = FakeFetcher("scrapling-http")
    envelope = _fetch(_CLOUD, browser, fetcher)
    assert fetcher.calls == []
    assert envelope["status"] == "ok"
    assert envelope["blocks"][0]["rows"] == [
        ["Cost-Optimized", "€ 5.99 per month, excl. VAT", "Currently not available"],
        ["Regular Performance", "€ 5.49 per month, excl. VAT", ""],
        ["General Purpose", "€ 36.99 per month, excl. VAT", ""],
    ]


class _DedicatedPage:
    def __init__(self, price: str) -> None:
        self.price = price

    async def evaluate(self, script: str) -> list[list[str]]:
        assert "shadowRoot" in script
        return [["AX162-R", self.price]]


def test_hetzner_without_plan_cards_falls_back_to_the_chain() -> None:
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, _CLOUD, html="<main>Cloud overview</main>"),
    )
    overview = "Compare cloud servers with flexible configurations and storage. " * 12
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=EngineReply("ok", 200, _CLOUD, "text/markdown", markdown=overview),
    )

    envelope = _fetch(_CLOUD, browser, fetcher)

    assert browser.calls == [_CLOUD]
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
