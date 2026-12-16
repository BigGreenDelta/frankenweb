"""Offline field disagreements through Core, HTTP, MCP and payload selection."""

import asyncio
import socket
from pathlib import Path
from typing import Any

import pytest
from curl_cffi.requests import AsyncSession, Headers, Response
from public_app import authenticated
from starlette.testclient import TestClient
from test_mcp_settings_discovery import initialize
from test_payloads import doc
from test_recovery import URL, app
from test_web_mcp import HEAD, call

from frankenweb import cache, chains, extraction
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.paths import Paths

FIXTURES = Path(__file__).parent / "fixtures" / "extraction"
ROOT = "https://downloads.example"
CASES = [
    (
        "branded-title",
        "/branded-title/",
        "File Download",
        "File Download - Build Better with Example Docs",
        "/static/example.txt",
        "text",
    ),
    (
        "promotional-title",
        "/promotional-title",
        "Sample table files to download",
        "Free Sample Table Files | Download and Preview",
        "/example-sales.csv",
        "csv",
    ),
]


def mock_download(monkeypatch: pytest.MonkeyPatch, url: str, parser: str, calls: list[str]) -> None:
    async def lookup(self: Any, host: str, port: None, **kwargs: Any) -> list:
        assert host == "downloads.example" and port is None
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]

    async def transport(self: AsyncSession, method: str, **kwargs: Any) -> Response:
        assert method == "GET" and kwargs["url"] == url
        assert kwargs["allow_redirects"] is False and not self.trust_env
        body = (
            b"Department,Quantity\nGarden Supplies,12\n" if parser == "csv" else b"Garden Supplies"
        )
        assert kwargs["content_callback"](body) == len(body)
        calls.append(url)
        response = Response()
        response.status_code = 200
        response.url = url
        media = "text/csv" if parser == "csv" else "text/plain"
        response.headers = Headers({"cache-control": "public, max-age=60", "content-type": media})
        return response

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    monkeypatch.setattr(AsyncSession, "request", transport)


@pytest.mark.parametrize(
    ("fixture", "page_path", "heading", "alternate", "file_path", "parser"), CASES
)
def test_visible_title_and_download_through_public_readers(
    paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
    fixture: str,
    page_path: str,
    heading: str,
    alternate: str,
    file_path: str,
    parser: str,
) -> None:
    url, file_url = ROOT + page_path, ROOT + file_path
    markup = (FIXTURES / f"{fixture}.html").read_text()
    page = EngineReply("ok", 200, url, "text/html", html=markup)
    router, source = app(paths, page)
    assert router.chains is not None
    browser = FakeBrowser("browser", reply=page)
    router.slots["browser"] = chains.Slot(browser, "free")
    router.cache = cache.Cache(paths.cache, router.chains)
    requests: list[str] = []
    mock_download(monkeypatch, file_url, parser, requests)
    with TestClient(authenticated(router), base_url="http://localhost", headers=HEAD) as web:
        initialize(web)
        args = {"intent": {"kind": "resource"}, "format": "json", "max_response_bytes": 32768}
        crawled = call(web, "crawl", urls=[url], fresh=True, **args)
        assert not crawled["isError"] and "structuredContent" not in crawled
        page_doc = doc(crawled["content"][0]["text"])
        assert page_doc["status"] == "ok" and page_doc["title"] == heading
        assert page_doc["cost"]["class"] == "free" and page_doc["cost"]["credits"] == 0
        identity = page_doc["extraction"]["fields"]["identity"]
        assert identity["state"] == "present" and identity["value"] == heading
        assert identity["sources"][0].endswith("/h1")
        assert {"value": alternate, "source": "html:og:title"} in identity["alternatives"]
        expected_name = file_path.rsplit("/", 1)[-1]
        files = page_doc["extraction"]["fields"]["files"]
        assert files["state"] == "present" and files["sources"]
        assert any(
            item["name"] == expected_name and item["href"] == file_url for item in files["value"]
        )
        listing = page_doc["available_on_request"]
        (item,) = [item for item in listing["items"] if item["name"] == expected_name]
        assert item["availability"] == "linked"
        hit = doc(call(web, "crawl", urls=[url], **args)["content"][0]["text"])
        assert hit["from_cache"] and hit["status"] == "ok" and hit["title"] == heading
        assert hit["extraction"] == page_doc["extraction"]
        assert hit["available_on_request"] == listing
        assert source.calls == [url] and browser.calls == [] and requests == []
        compact = doc(call(web, "crawl", urls=[url], max_chars=50, **args)["content"][0]["text"])
        assert compact["from_cache"] and compact["status"] == "ok" and "extraction" not in compact
        http_response = web.post("/v0/fetch", json=args | {"url": url, "format": "markdown"})
        assert alternate.replace("|", r"\|") in http_response.json()["blocks"][0]
        assert source.calls == [url, url] and browser.calls == [] and requests == []
        router.slots["http"] = chains.Slot(HttpEngine(EngineContext("http", "test")), "free")
        selection = {"result": listing["result"], "id": item["id"], "format": "json"}
        read = doc(
            call(web, "read_payload", max_response_bytes=4096, **selection)["content"][0]["text"]
        )
        assert read["status"] == "ok" and read["cost"]["credits"] == 0
        assert (
            read["payload"]["result"] == listing["result"] and read["payload"]["id"] == item["id"]
        )
        assert read["payload"]["source"] == file_url and read["payload"]["parser"] == parser
        if parser == "csv":
            assert read["blocks"][0]["rows"] == [["Garden Supplies", "12"]]
        else:
            assert "Garden Supplies" in read["markdown"]
        del web.headers["mcp-session-id"]
        refused = doc(call(web, "read_payload", **selection)["content"][0]["text"])
        assert refused["status"] == "blocked" and requests == [file_url]


@pytest.mark.parametrize(
    ("field", "required", "status", "state"),
    [
        ("identity", [], "partial", "conflicting"),
        ("files", [], "partial", "conflicting"),
        ("downloads", [], "ok", "conflicting"),
        ("downloads", ["downloads"], "partial", "conflicting"),
        ("licence", ["licence"], "partial", "missing"),
    ],
)
def test_only_material_gaps_degrade_the_result(
    paths: Paths, field: str, required: list[str], status: str, state: str
) -> None:
    if field == "identity":
        markup = (FIXTURES / "distinct-item-conflict.html").read_text()
        url = ROOT + "/distinct-item-conflict/"
    else:
        url = URL
        markup = (
            '<main><h1>Inspection notes</h1><a download="report.csv" href="/report.csv">Report</a>'
            "<p>Downloads: 2</p><p>Downloads: 4</p></main>"
        )
        if field == "files":
            markup += (
                '<script type="application/json">{"url":"'
                + url
                + '","name":"Inspection notes","files":[{"name":"report.csv","url":"/other.csv"}]}'
                "</script>"
            )
    page = EngineReply("ok", 200, url, "text/html", html=markup)
    router, source = app(paths, page)
    browser = FakeBrowser("browser", reply=page)
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    if status == "ok":
        router.slots["browser"] = chains.Slot(browser, "free")
    with TestClient(authenticated(router), base_url="http://localhost") as web:
        args = {
            "url": url,
            "format": "json",
            **({"intent": {"required": required}} if required else {}),
        }
        response = web.post("/v0/fetch", json=args | {"fresh": True})
        first = doc(response.json()["blocks"][0])
        evidence = first["extraction"]["fields"][field]
        assert first["status"] == status and evidence["state"] == state
        assert evidence["value"] is None
        assert any(f"{field} ({state})" in warning for warning in first["warnings"]) == (
            status == "partial"
        )
        if field == "downloads":
            assert [obs["value"] for obs in evidence["alternatives"]] == [2, 4]
        if field == "identity":
            assert {obs["value"] for obs in evidence["alternatives"]} == {
                "North Pump Inspection",
                "South Pump Inspection - Build Better with Example Docs",
            }
        hit = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
        assert hit["from_cache"] and hit["status"] == status
        assert hit["extraction"] == first["extraction"]
        assert source.calls == [url] and browser.calls == []


@pytest.mark.parametrize(
    "headings",
    [
        "<h1>Downloads</h1>",
        "<h1>Service manual</h1><h1>Parts catalogue</h1>",
        "<h1 hidden>Service manual</h1><h1>Parts catalogue</h1>",
        '<div style="display: none"><h1>Service manual</h1></div><h1>Parts catalogue</h1>',
    ],
)
def test_generic_or_ambiguous_visible_heading_stays_unresolved(headings: str) -> None:
    title = "Downloads" if headings == "<h1>Downloads</h1>" else "Service manual"
    page = (
        f'<head><meta property="og:url" content="{URL}">'
        f'<meta property="og:title" content="{title} - Example Docs">'
        '<meta property="og:site_name" content="Example Docs"></head>'
        f'<main>{headings}<a download href="/report.csv">report.csv</a></main>'
    )
    report = extraction.inspect_html(page, URL, extraction.Intent("resource"))
    assert report.gaps == ("identity",)
    assert report.fields["identity"].state == "conflicting"


@pytest.mark.parametrize("require_identity", [False, True])
def test_article_exposes_identity_conflict_outside_default_contract(
    paths: Paths, require_identity: bool
) -> None:
    markup = (
        f'<head><meta property="og:url" content="{URL}">'
        '<meta property="og:title" content="Mapping the South Coast"></head>'
        "<main><article><h1>Mapping the North Coast</h1><p>"
        + "The map marks the public path from the harbour to the north shore. " * 20
        + "</p></article></main>"
    )
    router, source = app(paths, EngineReply("ok", 200, URL, "text/html", html=markup))
    with TestClient(authenticated(router), base_url="http://localhost") as web:
        args = {"url": URL, "format": "json", "intent": {"required": ["identity"]}}
        if not require_identity:
            del args["intent"]
        result = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    report = result["extraction"]
    assert report["kind"] == "article"
    assert report["fields"]["heading"]["value"] == "Mapping the North Coast"
    assert report["fields"]["identity"]["state"] == "conflicting"
    assert ("identity" in report["required"]) == require_identity
    assert result["status"] == ("partial" if require_identity else "ok")
    assert source.calls == [URL]
