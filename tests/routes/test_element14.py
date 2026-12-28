import asyncio
import json

import pytest

from frankenweb.chains import RequestOpts
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.logs import REDACTOR
from frankenweb.routes.base import RouteContext
from frankenweb.routes.element14 import Element14Route, render, request_params
from frankenweb.secrets import OpError, TokenHolder


@pytest.mark.parametrize("host", ["cpc.farnell.com", "uk.farnell.com"])
@pytest.mark.parametrize(
    "path", ["/search", "/w/search", "/search/prl/results", "/w/search/prl/results"]
)
def test_search(host: str, path: str) -> None:
    params, warnings = request_params(
        f"https://{host}{path}?st=24V+heater&page=3&pageSize=10&brand=example"
    )
    assert params["storeInfo.id"] == host
    assert params["term"] == "any:24V heater"
    assert params["resultsSettings.offset"] == "20"
    assert params["resultsSettings.numberOfResults"] == "10"
    assert warnings == ["Unsupported filter ignored: brand"]


@pytest.mark.parametrize("host", ["cpc.farnell.com", "uk.farnell.com"])
@pytest.mark.parametrize("path", ["/search/prl/results/2", "/w/search/prl/results/2/"])
def test_search_path_page(host: str, path: str) -> None:
    params, warnings = request_params(f"https://{host}{path}?st=fuse")
    assert params["resultsSettings.offset"] == "25"
    assert not warnings


@pytest.mark.parametrize("query_page", [2, 3])
def test_search_path_and_query_pages(query_page: int) -> None:
    params, warnings = request_params(
        f"https://uk.farnell.com/search/prl/results/2?st=fuse&pg={query_page}&pageSize=10"
    )
    assert params["resultsSettings.offset"] == "10"
    if query_page == 2:
        assert not warnings
    else:
        assert warnings == ["Using path page 2 instead of query page 3"]


@pytest.mark.parametrize("page", ["0", "1000000", "9" * 5000], ids=["zero", "large", "huge"])
def test_invalid_path_page(page: str) -> None:
    url = "https://cpc.farnell.com/search/prl/results"
    assert request_params(f"{url}/{page}?st=fuse") == request_params(f"{url}?st=fuse&page={page}")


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
    assert "Could not read the element14 API key" in asyncio.run(route.run(ctx)).reason


@pytest.mark.parametrize(
    "path", ["/w/fuses", "/w/search", "/search?st=", "/c/fuses/prl/results/2?st=fuse"]
)
def test_category_guidance(path: str) -> None:
    ctx = RouteContext(f"https://uk.farnell.com{path}", 2, RequestOpts())
    page = asyncio.run(Element14Route().run(ctx))
    assert page.status == "final"
    assert "/search?st=fuse" in page.reason


@pytest.mark.parametrize("failure", ["exception", "http", "json", "error", "reflection"])
def test_no_key_in_failures(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")
    reader = Reader()
    reader.set(b"mock")
    log = []

    def fail(url: str) -> EngineReply:
        log.append(REDACTOR.scrub(f"request to {url} using sample-credential"))
        if failure == "exception":
            raise RuntimeError(url)
        if failure == "http":
            return EngineReply("failed", 403, url, error=url)
        if failure == "json":
            return EngineReply("ok", 200, url, raw=url.encode())
        if failure == "error":
            data = {"error": {"message": url}}
        else:
            item = {**FUSE, "displayName": url}
            data = {"keywordSearchReturn": {**RESULT, "products": [item]}}
        return EngineReply("ok", 200, url, raw=json.dumps(data).encode())

    http = FakeFetcher("http", reply=fail)
    ctx = RouteContext("https://uk.farnell.com/search?st=fuse", 2, RequestOpts(), http)
    page = asyncio.run(Element14Route(reader).run(ctx))
    assert log and page.status == "final" and page.no_cache
    for secret in ("sample-credential", "callInfo.apiKey"):
        assert secret not in repr((page, log))


def test_missing_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FW_ELEMENT14_REF", raising=False)
    reader = Reader()
    reader.set(b"mock")
    ctx = RouteContext("https://uk.farnell.com/search?st=fuse", 2, RequestOpts())
    page = asyncio.run(Element14Route(reader).run(ctx))
    assert "Missing element14 API key" in page.reason and reader.reads == 0


@pytest.mark.parametrize("found", [True, False])
def test_order_lookup(monkeypatch: pytest.MonkeyPatch, found: bool) -> None:
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")
    reader = Reader()
    reader.set(b"mock")
    body = json.dumps(
        {"premierFarnellPartNumberReturn": RESULT if found else {"numberOfResults": 0}}
    )
    http = FakeFetcher("http", reply=EngineReply("ok", 200, "", raw=body.encode()))
    ctx = RouteContext("https://uk.farnell.com/dp/1360825", 2, RequestOpts(), http)
    page = asyncio.run(Element14Route(reader).run(ctx))
    assert "term=id%3A1360825" in http.calls[0]
    assert page.status == "ok" and page.no_cache
    assert ("Price breaks" if found else "No results") in page.markdown


def test_wrong_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")
    reader = Reader()
    reader.set(b"mock")
    body = json.dumps({"keywordSearchReturn": RESULT}).encode()
    http = FakeFetcher("http", reply=EngineReply("ok", 200, "", raw=body))
    ctx = RouteContext("https://uk.farnell.com/dp/1360825", 2, RequestOpts(), http)
    assert asyncio.run(Element14Route(reader).run(ctx)).reason == "Invalid element14 API response"


@pytest.mark.parametrize(
    ("status", "detail", "reason"),
    [
        (200, "200001", "has no such product"),
        (400, "200004", "has no such product"),
        (500, "200001", "has no such product"),
        (403, "Developer Over Qps", "request limit reached"),
        (403, "Developer Over Rate", "request limit reached"),
        (429, "", "request limit reached"),
        (403, "Developer Inactive", "refused the API key"),
        (401, "", "refused the API key"),
        (503, "", "service is unavailable"),
        (None, "", "service is unavailable"),
    ],
)
def test_refusal(
    monkeypatch: pytest.MonkeyPatch, status: int | None, detail: str, reason: str
) -> None:
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")
    reader = Reader()
    reader.set(b"mock")
    if detail.isdigit():
        fault = {"searchException": {"exceptionCode": detail, "message": "sample-credential"}}
        raw = json.dumps({"Fault": {"Detail": fault}}).encode()
    else:
        raw = detail.encode() + b" sample-credential"
    reply = EngineReply("ok" if status == 200 else "failed", status, "", raw=raw)
    ctx = RouteContext(
        "https://uk.farnell.com/dp/1360825", 2, RequestOpts(), FakeFetcher("http", reply=reply)
    )
    page = asyncio.run(Element14Route(reader).run(ctx))
    assert page.status == "final" and page.reason == "element14 " + reason
    assert "sample-credential" not in repr(page)


@pytest.mark.parametrize("failure", [OpError, OSError])
def test_key_retry(monkeypatch: pytest.MonkeyPatch, failure: type[Exception]) -> None:
    _now = 100
    monkeypatch.setattr("frankenweb.routes.element14.monotonic", lambda: _now)
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")

    class FlakyReader(Reader):
        def read(self, ref: str) -> bytes:
            key = super().read(ref)
            if self.reads == 1:
                raise failure("sample-credential")
            return key

    reader = FlakyReader()
    reader.set(b"mock")
    route = Element14Route(reader)
    body = json.dumps({"keywordSearchReturn": RESULT}).encode()
    http = FakeFetcher("http", reply=EngineReply("ok", 200, "", raw=body))
    ctx = RouteContext("https://uk.farnell.com/search?st=fuse", 2, RequestOpts(), http)
    for _now in (100, 399):
        assert asyncio.run(route.run(ctx)).reason == "Could not read the element14 API key"
    assert reader.reads == 1 and not http.calls
    for _now in (400, 800):
        assert asyncio.run(route.run(ctx)).status == "ok"
    assert reader.reads == 2


@pytest.mark.parametrize(
    "path",
    [
        "/dp/1360825?st=solder&krypto=x",
        "/search?st=fuse&gclid=x&utm_source=x&CMP=x&ost=x&krypto=x&ddkey=x&gs=x",
    ],
)
def test_tracking(path: str) -> None:
    params, warnings = request_params(f"https://uk.farnell.com{path}")
    assert not warnings
    assert render(params, RESULT, warnings).status == "ok"


@pytest.mark.parametrize(
    "result", [{"numberOfResults": 25}, {"numberOfResults": 24, "products": []}]
)
def test_empty_page(result: dict[str, object]) -> None:
    params, warnings = request_params("https://uk.farnell.com/search?st=fuse&page=2")
    page = render(params, result, warnings)
    assert page.status == "ok"
    assert (
        f"No results on this page. {result['numberOfResults']} results in total." in page.markdown
    )
