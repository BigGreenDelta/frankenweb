"""Offline field disagreements through Core, HTTP, MCP and payload selection."""

import asyncio
import json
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
from frankenweb.engines.base import Captured, EngineContext, EngineReply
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
@pytest.mark.parametrize(
    ("heading", "title"),
    [("Mapping the North Coast", "Mapping the South Coast"), ("Oak to Elm", "Elm to Oak")],
)
def test_article_exposes_identity_conflict_outside_default_contract(
    paths: Paths, require_identity: bool, heading: str, title: str
) -> None:
    markup = (
        f'<head><meta property="og:url" content="{URL}">'
        f'<meta property="og:title" content="{title}"></head>'
        f"<main><article><h1>{heading}</h1><p>"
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
    assert report["fields"]["heading"]["value"] == heading
    assert report["fields"]["identity"]["state"] == "conflicting"
    assert ("identity" in report["required"]) == require_identity
    assert result["status"] == ("partial" if require_identity else "ok")
    assert source.calls == [URL]


@pytest.mark.parametrize(
    ("heading", "title"),
    [
        ("Inspection Manual", "Inspection Manual | Example Docs"),
        ("Inspection Manual", "Example Docs: Inspection Manual"),
        ("Inspection Manual", "Inspection Manual · Example Docs"),
        ("Inspection Manual", "Inspection Manual | docs.example"),
        ("Inspection Manual", "Inspection Manual - Practical advice from Example Docs"),
        ("Guide d’inspection", "Guide d'inspection - Des conseils avec Exemple Docs"),
        ("Примеры CSV", "Бесплатные примеры CSV | Скачать"),
        ("Inspection Manual", "Inspection Manual (TXT, 1 KB)"),
        ("Inspection Manual", "Inspection Manual."),
        ("Sample table files", "Free Sample Table Files | Download &amp; Preview"),
        ("Manual for Pump Inspection", "Pump Inspection Manual"),
        ("Sample table files for download", "Free Sample Table Files | Download &amp; Preview"),
        ("Inventory data files to download", "Download Inventory Data Files | Example Docs"),
        ("Inventory data files to download", "Inventory Data Files - Free Download | Example Docs"),
        ("Inventory data files to download", "Inventory Data Files Download | Example Docs"),
        ("Inventory data files to download", "Free Download: Inventory Data Files"),
        ("Inventory data files to download", "Free Download Inventory Data Files"),
        ("Inventory data files to download", "Inventory Data Files | Free Download"),
        (
            "Inventory data files to download",
            "Free Inventory Data Files to Download | Example Docs",
        ),
        ("Guide to Filters", "The Guide to Filters | Example Docs"),
        ("Guide to Filters", "A Guide to Filters | Example Docs"),
        ("Introduction to Filters", "Introduction Filters | Example Docs"),
        ("Guide to Filters", "Free Guide to Filters | Example Docs"),
        ("Oak - Elm Timetable", "Oak - Elm Timetable - Example Rail"),
        ("Oak\u2013Elm Timetable", "Oak\u2014Elm Timetable | Example Rail"),
        ("Step-by-Step Filter Guide", "Filter Guide Step by Step | Example Docs"),
        ('Inspection Manual <span class="sr-only">(text file)</span>', "Inspection Manual"),
    ],
)
def test_general_title_reconciliation_for_named_downloads(
    paths: Paths, heading: str, title: str
) -> None:
    label = heading.partition(" <span")[0]
    alternate = title.replace("&amp;", "&")
    markup = (
        f'<head><meta property="og:url" content="{URL}">'
        f'<meta property="og:title" content="{title}"><title>{title}</title></head>'
        f'<main><h1>{heading}</h1><a download="manual.txt" href="/manual.txt">File</a></main>'
    )
    page = EngineReply("ok", 200, URL, "text/html", html=markup)
    router, source = app(paths, page)
    browser = FakeBrowser("browser", reply=page)
    router.slots["browser"] = chains.Slot(browser, "free")
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    with TestClient(authenticated(router)) as web:
        args = {"url": URL, "format": "json", "intent": {"kind": "resource"}}
        result = doc(web.post("/v0/fetch", json=args | {"fresh": True}).json()["blocks"][0])
        hit = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    assert not result["from_cache"] and result["status"] == "ok" and result["title"] == label
    identity = result["extraction"]["fields"]["identity"]
    assert identity["value"] == label and identity["state"] == "present"
    if alternate != label:
        assert {"value": alternate, "source": "html:og:title"} in identity["alternatives"]
    assert hit["from_cache"] and hit["status"] == "ok" and hit["title"] == label
    assert hit["extraction"] == result["extraction"]
    assert source.calls == [URL] and browser.calls == []


@pytest.mark.parametrize(
    ("kind", "heading", "title", "structured_name"),
    [
        ("resource", "Pump Manual v1.2", "Pump Manual v1.3 | Example Docs", ""),
        ("resource", "Pump Report 4", "Pump Report 4 | 2026", ""),
        ("resource", "North Pump Manual", "North Pump Manual | South Pump Manual", ""),
        ("resource", "Oak to Elm Route", "Elm to Oak Route | Example Docs", ""),
        ("resource", "Copper versus Brass", "Brass versus Copper | Example Docs", ""),
        ("resource", "Copper versus Brass", "The Copper against Brass | Example Docs", ""),
        ("resource", "Team A versus Team B", "The Team versus Team B | Example Sports", ""),
        ("resource", "Oak to Elm Route", "Oak from Elm Route | Example Docs", ""),
        ("resource", "Oak to Elm Route", "Oak Elm Route to | Example Docs", ""),
        (
            "resource",
            "Guide to Pumps and Valves",
            "The Guide to Pumps for Valves | Example Docs",
            "",
        ),
        ("resource", "Oak - Elm Timetable", "Elm - Oak Timetable | Example Rail", ""),
        ("resource", "Oak\u2013Elm Timetable", "Elm\u2013Oak Timetable | Example Rail", ""),
        ("resource", "Oak\u2014Elm Timetable", "Elm\u2014Oak Timetable - Example Rail", ""),
        ("resource", "Oak \u2013 Elm Timetable", "The Elm \u2013 Oak Timetable | Example Rail", ""),
        ("resource", "Oak\u2013Elm Timetable", "Elm \u2013 Oak Timetable | Example Rail", ""),
        ("resource", "Oak \u2013 Elm Timetable", "Elm\u2013Oak Timetable | Example Rail", ""),
        ("resource", "Oak - Elm Timetable", "The Oak | Elm Timetable", ""),
        ("resource", "Oak - Elm Timetable", "Free Oak - Elm Weekend Timetable", ""),
        ("resource", "Oak - Elm Timetable", "The Oak - Elm Timetable | Elm Express", ""),
        ("resource", "A to B Transfers", "B Transfers | Example Docs", ""),
        ("resource", "A to Z of Pumps", "Z of Pumps | Example Docs", ""),
        ("resource", "A to Z Guide", "A Guide | Example Docs", ""),
        ("resource", "A to B Transfers", "B to A Transfers | Example Docs", ""),
        ("resource", "Annual Report 2024\u20132025", "2025\u20132024 Annual Report", ""),
        ("resource", "Annual Report 2024\u20132025", "2024\u20132026 Annual Report", ""),
        ("resource", "Annual Report 2024\u20132025", "2024 Annual Report", ""),
        ("resource", "Annual Report 2024\u20132025", "2024 Annual Report 2025", ""),
        ("resource", "Annual Report 2024\u20132025", "2024\u20132025 Report Annual", ""),
        ("resource", "Monday\u2013Friday Timetable", "Timetable Monday\u2013Friday", ""),
        ("resource", "Guide to Filters", "Advanced Guide to Filters | Example Docs", ""),
        ("resource", "Oak to Elm data to download", "Download Elm to Oak Data | Example Docs", ""),
        ("resource", "Oak to Elm Data", "Oak to Elm Data", "Elm to Oak Data"),
        ("resource", "Pump Manual", "Regional Pump Manual | Example Docs", ""),
        ("resource", "Pump Manual", "Pump Manual | Example Docs", "Valve Manual"),
        ("resource", "Pump Manual v1.2", "Pump Manual v1.2", "Pump Manual v1.3"),
        ("product", "Blue Kettle", "Blue Kettle | Large", "Blue Kettle"),
    ],
)
def test_subject_conflicts_keep_required_identity_unresolved(
    paths: Paths, kind: str, heading: str, title: str, structured_name: str
) -> None:
    metadata = {
        "@type": "Product" if kind == "product" else "Dataset",
        "name": structured_name,
        "url": URL,
        "sku": "K-1",
        "offers": {"@type": "Offer", "price": "19", "priceCurrency": "GBP"},
    }
    script = (
        f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
        if structured_name
        else ""
    )
    link = '<a download="export.txt" href="/export.txt">File</a>' if kind == "resource" else ""
    markup = (
        f'<head><meta property="og:url" content="{URL}">'
        f'<meta property="og:title" content="{title}">{script}</head>'
        f"<main><h1>{heading}</h1>{link}</main>"
    )
    page = EngineReply("ok", 200, URL, "text/html", html=markup)
    router, source = app(paths, page)
    browser = FakeBrowser("browser", reply=page)
    router.slots["browser"] = chains.Slot(browser, "free")
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    with TestClient(authenticated(router)) as web:
        args = {"url": URL, "format": "json", "intent": {"kind": kind}}
        result = doc(web.post("/v0/fetch", json=args | {"fresh": True}).json()["blocks"][0])
        hit = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    identity = result["extraction"]["fields"]["identity"]
    assert not result["from_cache"] and result["status"] == "partial"
    assert identity["state"] == "conflicting" and identity["value"] is None
    assert {"value": heading, "source": "html:/html/body/main/h1"} in identity["alternatives"]
    if title != heading:
        assert {"value": title, "source": "html:og:title"} in identity["alternatives"]
    if structured_name and structured_name != heading:
        assert {"value": structured_name, "source": "json-ld:name"} in identity["alternatives"]
    assert hit["from_cache"] and hit["status"] == "partial" and hit["title"] == result["title"]
    assert hit["extraction"] == result["extraction"]
    assert source.calls == [URL] and browser.calls == [URL]


@pytest.mark.parametrize(
    ("kind", "heading", "alternate", "alternate_source", "site"),
    [
        ("resource", "Tables: Costs", "Tables: Costs | Example Archive", "html:og:title", ""),
        ("resource", "Guide: Assembly", "Guide: Assembly - Example Archive", "html:title", ""),
        ("resource", "Oak - Elm Timetable", "The Oak - Elm Timetable", "html:og:title", ""),
        (
            "resource",
            "Oak - Elm Data to Download",
            "Download Oak - Elm Data | Example Docs",
            "html:og:title",
            "Example Docs",
        ),
        (
            "resource",
            "Oak - Elm Data to Download",
            "Oak - Elm Data | Free Download | Example Docs",
            "html:og:title",
            "Example Docs",
        ),
        (
            "resource",
            "Oak \u2013 Elm Timetable",
            "Free Oak \u2013 Elm Timetable - Example Rail",
            "html:og:title",
            "Example Rail",
        ),
        (
            "resource",
            "Oak\u2013Silver-Pine Timetable",
            "The Oak \u2014 Silver-Pine Timetable | Example Rail",
            "html:og:title",
            "Example Rail",
        ),
        ("resource", "Oak \u2013 Elm Timetable", "The Oak\u2013Elm Timetable", "html:og:title", ""),
        ("resource", "The A to Z of Pumps", "A to Z of Pumps", "html:og:title", ""),
        ("resource", "A to B Transfers", "A B Transfers | Example Docs", "html:og:title", ""),
        ("resource", "A to B Transfers", "The A to B Transfers", "html:og:title", ""),
        (
            "resource",
            "A To-Do List Template",
            "To-Do List Template | Example Docs",
            "html:og:title",
            "",
        ),
        (
            "resource",
            "A From-Scratch Guide",
            "From-Scratch Guide | Example Docs",
            "html:og:title",
            "",
        ),
        (
            "resource",
            "A To-Do List Template",
            "The To-Do List Template | Example Docs",
            "html:og:title",
            "",
        ),
        (
            "resource",
            "A to-do apps compared",
            "To-do apps compared | Example Docs",
            "html:og:title",
            "",
        ),
        (
            "resource",
            "A To Do List Template",
            "To Do List Template | Example Docs",
            "html:og:title",
            "",
        ),
        (
            "article",
            "A To-Do List Template",
            "To-Do List Template | Example News",
            "html:og:title",
            "",
        ),
        (
            "resource",
            "Annual Report 2024\u20132025",
            "2024\u20132025 Annual Report | Example Docs",
            "html:og:title",
            "Example Docs",
        ),
        (
            "resource",
            "2024 \u2013 2025 Annual Report",
            "Annual Report 2024 \u2013 2025 | Example Docs",
            "html:og:title",
            "Example Docs",
        ),
        ("resource", "Material Index", "Material Index.", "json-ld:name", ""),
        ("resource", "Material Index", "Material Index | Example Archive", "json-ld:name", ""),
        ("product", "Lamp: Brass", "Lamp: Brass | Example Shop", "html:og:title", "Example Shop"),
        ("article", "Design: Lighting", "Design: Lighting | Example News", "html:og:title", ""),
    ],
)
def test_decorated_page_and_bound_names_preserve_visible_title(
    paths: Paths, kind: str, heading: str, alternate: str, alternate_source: str, site: str
) -> None:
    head = f'<meta property="og:site_name" content="{site}">' if site else ""
    if alternate_source == "html:og:title":
        head += (
            f'<meta property="og:url" content="{URL}">'
            f'<meta property="og:title" content="{alternate}">'
        )
    elif alternate_source == "html:title":
        head += f"<title>{alternate}</title>"
    if alternate_source == "json-ld:name":
        metadata = {"@type": "Dataset", "url": URL, "name": alternate, "license": "Example terms"}
        head += f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
    elif kind == "product":
        metadata = {
            "@type": "Product",
            "name": heading,
            "sku": "L-8",
            "offers": {"@type": "Offer", "price": "25", "priceCurrency": "GBP"},
        }
        head += f'<script type="application/ld+json">{json.dumps(metadata)}</script>'

    content = f"<h1>{heading}</h1>"
    if kind == "resource":
        content += '<a download="index.txt" href="/index.txt">Index</a>'
    elif kind == "product":
        content += "<p>" + "The lamp has an adjustable shade and a brass base. " * 12 + "</p>"
    elif kind == "article":
        content = "<article>" + content + "<p>" + "The review covers the lighting. " * 20
        content += "</p></article>"
    markup = f"<head>{head}</head><main>{content}</main>"
    page = EngineReply("ok", 200, URL, "text/html", html=markup)
    router, source = app(paths, page)
    browser = FakeBrowser("browser", reply=page)
    router.slots["browser"] = chains.Slot(browser, "free")
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    with TestClient(authenticated(router)) as web:
        args = {"url": URL, "format": "json", "intent": {"kind": kind}}
        first = doc(web.post("/v0/fetch", json=args | {"fresh": True}).json()["blocks"][0])
        hit = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    assert not first["from_cache"] and first["status"] == "ok" and first["title"] == heading
    assert hit["from_cache"] and hit["status"] == "ok" and hit["title"] == heading
    assert hit["extraction"] == first["extraction"]
    report = first["extraction"]
    assert ("identity" in report["required"]) == (kind != "article")
    identity = report["fields"]["identity"]
    assert identity["state"] == "present" and identity["value"] == heading
    assert {"value": alternate, "source": alternate_source} in identity["alternatives"]
    if alternate_source == "json-ld:name":
        assert report["fields"]["licence"]["value"] == "Example terms"
    assert source.calls == [URL] and browser.calls == []


@pytest.mark.parametrize(
    ("scopes", "signal"),
    [
        (("article",), "metadata"),
        (("article",), "og"),
        (("section",), "og"),
        (("article",), ""),
        (("article", "section"), ""),
    ],
)
def test_corroboration_precedes_heading_scope_filter(
    paths: Paths, scopes: tuple[str, ...], signal: str
) -> None:
    category = "Bulletins"
    heading = "Workshop opens"
    head = ""
    if signal == "metadata":
        head = (
            '<script type="application/ld+json">'
            f'{{"@type":"Article","headline":"{heading}"}}</script>'
        )
    elif signal == "og":
        head = (
            f'<meta property="og:url" content="{URL}">'
            f'<meta property="og:title" content="{heading} | Example News">'
            '<meta property="og:site_name" content="Example News">'
        )
    content = f"<h1>{heading}</h1><p>{'The new workshop serves the neighborhood. ' * 20}</p>"
    for scope in reversed(scopes):
        content = f"<{scope}>{content}</{scope}>"
    markup = f"<head>{head}</head><main><h1>{category}</h1>{content}</main>"
    page = EngineReply("ok", 200, URL, "text/html", html=markup)
    router, source = app(paths, page)
    browser = FakeBrowser("browser", reply=page)
    router.slots["browser"] = chains.Slot(browser, "free")
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    with TestClient(authenticated(router)) as web:
        args = {
            "url": URL,
            "format": "json",
            "intent": {"kind": "article", "required": ["identity"]},
        }
        first = doc(web.post("/v0/fetch", json=args | {"fresh": True}).json()["blocks"][0])
        hit = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    report = first["extraction"]
    assert set(report["required"]) == {"heading", "body", "identity"}
    assert report["fields"]["body"]["state"] == "present"
    assert first["status"] == ("ok" if signal else "partial")
    for field in ("heading", "identity"):
        evidence = report["fields"][field]
        assert evidence["state"] == ("present" if signal else "conflicting")
        assert evidence["value"] == (heading if signal else None)
        assert {"value": category, "source": "html:/html/body/main/h1"} in evidence["alternatives"]
        if not signal:
            assert {"value": heading, "source": f"html:/html/body/main/{'/'.join(scopes)}/h1"} in (
                evidence["alternatives"]
            )
    assert hit["from_cache"] and hit["extraction"] == report and source.calls == [URL]
    assert browser.calls == []


def test_thin_resource_still_renders_when_a_required_field_is_missing(paths: Paths) -> None:
    heading = "Index: Materials"
    body = f'<main><h1>{heading}</h1><a download="index.txt" href="/index.txt">Index</a></main>'
    initial = EngineReply("ok", 200, URL, "text/html", html=body)
    metadata = {"@type": "Dataset", "url": URL, "name": heading, "license": "Example terms"}
    script = f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
    rendered = EngineReply("ok", 200, URL, "text/html", html=script + body)
    router, source = app(paths, initial)
    browser = FakeBrowser("browser", reply=rendered)
    router.slots["browser"] = chains.Slot(browser, "free")
    with TestClient(authenticated(router)) as web:
        args = {"url": URL, "format": "json", "intent": {"required": ["licence"]}, "fresh": True}
        result = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    assert result["status"] == "ok"
    report = result["extraction"]
    assert set(report["required"]) == {"identity", "files", "licence"}
    assert report["fields"]["identity"]["value"] == heading
    assert report["fields"]["licence"]["value"] == "Example terms"
    assert source.calls == [URL] and browser.calls == [URL]


@pytest.mark.parametrize("section", ["section", "aside"])
@pytest.mark.parametrize(
    "signal", ["product", "embedded", "observed", "file-conflict", "article", "article-jsonld"]
)
def test_subordinate_headings_preserve_primary_evidence(
    paths: Paths, section: str, signal: str
) -> None:
    heading = "Harbour survey"
    notes = f"<{section}><h1>Background</h1></{section}>"
    paragraphs = "<p>" + "The survey describes the paths open to the public. " * 30 + "</p>"
    content = f"<h1>{heading}</h1>{paragraphs}{notes}"
    records = {"url": URL, "name": heading, "downloads": 3}
    captured = []
    script = ""
    if signal == "product":
        metadata = {
            "@type": "Product",
            "name": heading,
            "sku": "H-3",
            "offers": {"@type": "Offer", "price": "19", "priceCurrency": "GBP"},
        }
        script = f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
    elif signal in {"observed", "embedded", "file-conflict"}:
        content += '<a download="survey.txt" href="/survey.txt">Survey</a>'
        if signal == "file-conflict":
            records["files"] = [{"name": "survey.txt", "url": "/different.txt"}]
        if signal != "embedded":
            captured.append(
                Captured(
                    f"{URL.rstrip('/')}/data",
                    200,
                    "application/json",
                    json.dumps(records).encode(),
                    public=True,
                )
            )
        else:
            script = f'<script type="application/json">{json.dumps(records)}</script>'
    else:
        content = f"<article><header><h1>{heading}</h1></header>{paragraphs}{notes}</article>"
        if signal == "article-jsonld":
            script = (
                '<script type="application/ld+json">'
                f'{{"@type":"Article","headline":"{heading}"}}</script>'
            )
    page = EngineReply(
        "ok", 200, URL, "text/html", html=f"{script}<main>{content}</main>", captured=captured
    )
    router, _ = app(paths, page)
    browser = FakeBrowser("browser", reply=page)
    router.slots["browser"] = chains.Slot(browser, "free")
    with TestClient(authenticated(router)) as web:
        args = {"url": URL, "format": "json"}
        result = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    report = result["extraction"]
    if signal == "file-conflict":
        assert result["status"] == "partial"
        fields = report["fields"]["files"]
        assert fields["state"] == "conflicting" and fields["value"] is None
        assert fields["sources"][0] == "html:download records"
        assert fields["sources"][1].startswith("observed:")
        return
    assert result["status"] == "ok" and browser.calls == []
    if signal == "product":
        assert report["kind"] == "product" and report["fields"]["price"]["value"] == "19"
    elif signal in {"embedded", "observed"}:
        assert report["kind"] == "resource" and report["fields"]["downloads"]["value"] == 3
    else:
        assert report["kind"] == "article" and report["fields"]["heading"]["value"] == heading


@pytest.mark.parametrize("is_brand", [False, True])
def test_standalone_page_header_distinguished_from_linked_site_brand(
    paths: Paths, is_brand: bool
) -> None:
    heading = '<a href="/">Example Docs</a>' if is_brand else "Harbour survey"
    markup = (
        f"<html><body><header><h1>{heading}</h1></header>"
        '<div><a download="survey.txt" href="/survey.txt">File</a></div></body></html>'
    )
    router, _ = app(paths, EngineReply("ok", 200, URL, "text/html", html=markup))
    with TestClient(authenticated(router)) as web:
        args = {"url": URL, "format": "json", "intent": {"kind": "resource"}}
        result = doc(web.post("/v0/fetch", json=args).json()["blocks"][0])
    identity = result["extraction"]["fields"]["identity"]
    assert result["status"] == ("partial" if is_brand else "ok")
    assert identity["value"] == (None if is_brand else heading)
