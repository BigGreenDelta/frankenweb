import asyncio
import json

import pytest

from frankenweb.chains import RequestOpts
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.routes.base import RouteContext
from frankenweb.routes.element14 import Element14Route, render, request_params
from frankenweb.secrets import TokenHolder


@pytest.mark.parametrize("host", ["cpc.farnell.com", "uk.farnell.com"])
@pytest.mark.parametrize("path", ["/search", "/w/search"])
def test_search(host: str, path: str) -> None:
    params, warnings = request_params(
        f"https://{host}{path}?st=24V+heater&page=3&pageSize=10&brand=example"
    )
    assert params["storeInfo.id"] == host
    assert params["term"] == "any:24V heater"
    assert params["resultsSettings.offset"] == "20"
    assert params["resultsSettings.numberOfResults"] == "10"
    assert warnings == ["Unsupported filter ignored: brand"]


def test_product() -> None:
    params, warnings = request_params("https://cpc.farnell.com/fuses/dp/FF01234/")
    assert params["term"] == "id:FF01234"
    assert not warnings


# Reduced from the Product Search REST large response and version additions.
FUSE = {
    "sku": "1360825",
    "displayName": "SCHURTER ceramic fuse",
    "translatedManufacturerPartNumber": "0001.1001",
    "translatedMinimumOrderQuality": 10,
    "packSize": 1,
    "orderMultiples": 10,
    "prices": [{"from": 10, "to": 90, "cost": 0.78}, {"from": 100, "cost": 0.62}],
    "stock": {"level": 518, "leastLeadTime": 63},
    "datasheets": [{"url": "https://example.org/fuse.pdf"}],
    "image": {"mainImageURL": "https://example.org/fuse.jpg"},
    "attributes": [{"attributeLabel": "Current", "attributeValue": "500", "attributeUnit": "mA"}],
}
RESULT = {"numberOfResults": 1, "products": [FUSE]}


def test_price_breaks() -> None:
    params, warnings = request_params("https://uk.farnell.com/dp/1360825")
    page = render(params, RESULT, warnings)
    for value in (
        "£0.78",
        "£0.62",
        "Stock: 518",
        "Lead time: 63",
        "Pack size: 1",
        "Order multiple: 10",
        "500 mA",
        "fuse.pdf",
        "fuse.jpg",
        "Farnell UK",
        "Delivery cost",
    ):
        assert value in page.markdown
    assert "VAT" not in page.markdown


def test_search_table() -> None:
    params, warnings = request_params("https://cpc.farnell.com/search?st=fuse")
    item = {**FUSE, "prices": [{"costIncTax": 1.2}], "stock": {"level": 0}}
    page = render(params, {**RESULT, "products": [item]}, warnings)
    assert "0001.1001 | 1360825 | £1.2 incl. VAT | 0 |" in page.markdown
    assert "https://cpc.farnell.com/dp/1360825" in page.markdown


class Reader(TokenHolder):
    reads = 0

    def read(self, ref: str) -> bytes:
        self.reads += 1
        assert ref == "test-reference"
        return b"sample-credential"


def test_secret_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")
    reader = Reader()
    reader.set(b"mock")
    route = Element14Route(reader)
    body = json.dumps({"keywordSearchReturn": RESULT}).encode()
    http = FakeFetcher("http", reply=EngineReply("ok", 200, "", raw=body))
    ctx = RouteContext("https://uk.farnell.com/search?st=fuse", 2, RequestOpts(), http)
    for _ in range(2):
        page = asyncio.run(route.run(ctx))
        assert page.status == "ok"
        assert "sample-credential" not in repr(page)
    assert reader.reads == 1
    assert not http.opts[0].follow_redirects
    assert "callInfo.apiKey=sample-credential" in http.calls[0]
    reader.set(None)
    assert "Missing element14" in asyncio.run(route.run(ctx)).reason


@pytest.mark.parametrize("path", ["/w/fuses", "/w/search", "/search?st="])
def test_category_guidance(path: str) -> None:
    ctx = RouteContext(f"https://uk.farnell.com{path}", 2, RequestOpts())
    page = asyncio.run(Element14Route().run(ctx))
    assert page.status == "final"
    assert "/search?st=fuse" in page.reason
