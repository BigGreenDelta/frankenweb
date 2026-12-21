import json
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.paths import resolve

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
        return [["AX42", self.price]]


@pytest.mark.parametrize(("price", "status"), [("€ 70.00", "ok"), ("", "partial")])
def test_hetzner_dedicated_only_reports_prices_obtained_from_browser(
    price: str, status: str
) -> None:
    browser = FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, _DEDICATED),
        page=_DedicatedPage(price),
    )
    envelope = _fetch(_DEDICATED, browser)
    assert envelope["status"] == status
    assert envelope["blocks"][0]["rows"] == [["AX42", price]]
