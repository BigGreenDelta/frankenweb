"""Offline acceptance through the authenticated HTTP and MCP tool entry points."""

import asyncio
import json
import socket
from dataclasses import replace
from typing import Any

import pytest
from curl_cffi.requests import AsyncSession, Headers, Response
from jsonschema import validate
from public_app import authenticated
from starlette.testclient import TestClient
from test_core import FakeFetcher, _core
from test_extraction import MODEL
from test_mcp_settings_discovery import LAN_URL, initialize, tools
from test_web_mcp import HEAD, rpc

from frankenweb import cache, chains, payloads, stats
from frankenweb.engines.base import Captured, EngineContext, EngineReply, FetchOpts
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.envelope.schema import envelope_schema
from frankenweb.paths import Paths

URL = "https://models.example.test/pages/desk-stand"
CSV_URL = "https://models.example.test/files/parts.csv"
CSV = b"Part,Width (mm)\nBase,80\nArm,12\n"


class Source(FakeFetcher):
    caps = frozenset({"public_payload"})

    def __init__(self, reply: EngineReply) -> None:
        super().__init__("http", reply)
        self.urls: list[str] = []

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        self.urls.append(url)
        if url != URL:
            assert opts.public_address and not opts.follow_redirects and not opts.cookies
            assert opts.want == {"raw"} and opts.max_bytes == payloads.MAX_BODY
            return EngineReply(
                "ok", 200, url, "application/zip", raw=b"PK\x03\x04opaque-marker", public=True
            )
        return self.reply


def doc(block: str) -> dict[str, Any]:
    parsed = json.loads(block)
    validate(parsed, envelope_schema())
    return parsed


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"cache-control": "public, max-age=60", "vary": "Accept-Encoding"}, "ok"),
        ({}, "ok"),
        ({"cache-control": "no-store"}, "ok"),
        ({"cache-control": "private"}, "blocked"),
        ({"cache-control": "public", "vary": "Cookie"}, "blocked"),
        ({"cache-control": "public", "set-cookie": "fixture=synthetic"}, "blocked"),
    ],
)
def test_one_off_payload_selection_checks_privacy_without_caching(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], status: str
) -> None:
    page = EngineReply(
        "ok",
        200,
        URL,
        "text/html",
        html=f'<main><h1>Parts list</h1><a download href="{CSV_URL}">Parts CSV</a></main>',
    )
    source = Source(page)
    router, recorder = _core(paths, source)
    requests: list[str] = []

    async def lookup(self: Any, host: str, port: None, **kwargs: Any) -> list:
        assert host == "models.example.test"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]

    async def transport(self: AsyncSession, method: str, **kwargs: Any) -> Response:
        assert method == "GET" and kwargs["url"] == CSV_URL
        assert kwargs["allow_redirects"] is False
        assert kwargs["content_callback"](CSV) == len(CSV)
        requests.append(kwargs["url"])
        response = Response()
        response.status_code = 200
        response.url = CSV_URL
        response.headers = Headers(headers | {"content-type": "text/csv"})
        return response

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    monkeypatch.setattr(AsyncSession, "request", transport)
    try:
        with TestClient(authenticated(router)) as web:
            response = web.post("/v0/fetch", json={"url": URL, "format": "json"})
            listing = doc(response.json()["blocks"][0])["available_on_request"]
            assert listing["items"][0]["availability"] == "linked"
            assert source.urls == [URL] and requests == []
            router.slots["http"] = chains.Slot(HttpEngine(EngineContext("http", "test")), "free")
            response = web.post(
                "/v0/read_payload",
                json={
                    "result": listing["result"],
                    "id": listing["items"][0]["id"],
                    "format": "json",
                },
            )
            selected = doc(response.json()["blocks"][0])
            assert selected["status"] == status
            assert requests == [CSV_URL]
            if status == "ok":
                assert selected["blocks"][0]["rows"] == [["Base", "80"], ["Arm", "12"]]
            else:
                assert not selected["blocks"] and not selected["markdown"]
    finally:
        recorder.close()


def test_t5_t6_on_mcp(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    links = "".join(f'<a href="/files/part-{i}.zip">Part {i}</a>' for i in range(20))
    html = (
        "<html><head><title>Desk stand</title></head><body><main><article>"
        "<h1>Desk stand</h1><p>"
        + "The base attaches to the arm. " * 170
        + "</p>"
        + links
        + links
        + '<a href="/files/parts.csv">CSV</a>'
        '<a download href="/files/signed.zip?signature=excluded">Signed link</a>'
        '<img src="/tracking-pixel.png"><script src="/app.js"></script>'
        "</article></main></body></html>"
    )
    source = Source(
        EngineReply(
            "ok",
            200,
            URL,
            "text/html",
            html=html,
            captured=[
                Captured(CSV_URL, 200, "text/csv", CSV, public=True),
                Captured(CSV_URL, 200, "text/csv", CSV, public=True),
                Captured(URL + "/private.csv", 200, "text/csv", b"private body marker"),
                Captured(CSV_URL + "?signature=excluded", 200, "text/csv", b"signed", public=True),
                Captured(
                    URL + "/excluded.csv",
                    200,
                    "text/csv",
                    b"email,person@example.test",
                    public=True,
                ),
            ],
        )
    )
    router, recorder = _core(paths, source)
    router.cache = cache.Cache(paths.cache, chains.http_only(["http"]))
    dns = []

    async def lookup(self: Any, host: str, port: None, **kwargs: Any) -> list:
        dns.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    monkeypatch.setenv("FW_SETTINGS_URL", LAN_URL)
    try:
        with TestClient(authenticated(router), base_url="http://localhost", headers=HEAD) as web:
            init = initialize(web)
            assert init["serverInfo"]["websiteUrl"] == LAN_URL
            assert LAN_URL in init["instructions"]
            for listed in (tools(web), tools(web, "2025-11-25")):
                assert set(listed) == {
                    "aliexpress_fetch_log",
                    "crawl",
                    "crawl_site",
                    "firecrawl_local_log",
                    "plate_ideas",
                    "plate_search",
                    "read_payload",
                    "reddit_posts",
                    "reddit_thread",
                    "search",
                    "site_sessions",
                }
                assert LAN_URL in listed["crawl"]["description"]
                schema = listed["read_payload"]["inputSchema"]
                assert set(schema["required"]) == {"result", "id", "format"}
                assert set(schema["properties"]) == {
                    "result",
                    "id",
                    "format",
                    "max_chars",
                    "max_response_bytes",
                }
                for name in ("crawl", "crawl_site"):
                    assert "intent" in listed[name]["inputSchema"]["properties"]
                for name in ("crawl", "crawl_site", "search", "reddit_posts", "reddit_thread"):
                    assert "max_response_bytes" in listed[name]["inputSchema"]["properties"]

            # Modern calls use the same stateless caller scope as the original payload test.
            del web.headers["mcp-session-id"]

            def tool(name: str, *, client: str = "reader", **args: Any) -> str:
                result = rpc(web, "tools/call", name=name, client=client, arguments=args)[-1][
                    "result"
                ]
                assert not result["isError"], result
                assert len(result["content"]) == 1 and "structuredContent" not in result
                return result["content"][0]["text"]

            args: dict[str, Any] = dict(urls=[URL], format="json", max_response_bytes=4096)
            first = tool("crawl", **args)
            parsed = doc(first)
            listing = parsed["available_on_request"]
            assert len(first.encode()) <= 4096 and parsed["truncated"]
            assert len(json.dumps(listing).encode()) <= 1024
            assert len(listing["items"]) == 5 and listing["omitted"] == 16
            assert not listing["scan_limited"]
            assert len({item["id"] for item in listing["items"]}) == 5
            assert listing["items"][0]["availability"] == "observed"
            assert listing["items"][0]["content_type"] == "text/csv"
            assert all(item["availability"] == "linked" for item in listing["items"][1:])
            assert all(
                word not in json.dumps(listing)
                for word in ("signature", "private", "excluded", "pixel", "app.js")
            )
            assert CSV.decode() not in first
            assert source.urls == [URL] and not dns
            md_args = args | {"format": "markdown"}
            pieces = []
            for _ in range(30):
                markdown = tool("crawl", **md_args)
                assert len(markdown.encode()) <= 4096
                header, content = markdown.split("\n---\n\n", 1)
                pieces.append(content)
                cursor = next(
                    (
                        json.loads(line.removeprefix("next_cursor: "))
                        for line in header.splitlines()
                        if line.startswith("next_cursor: ")
                    ),
                    None,
                )
                if cursor is None:
                    break
                md_args["cursor"] = cursor
            else:
                pytest.fail("Markdown pagination did not finish")
            menu = "".join(pieces).split("## Available on request", 1)[1]
            assert len(menu.encode()) <= 1024
            assert menu.count("\n- ") == 5 and "16 omitted" in menu
            cached = doc(tool("crawl", **args))
            assert cached["from_cache"] and cached["available_on_request"] == listing
            assert "available_on_request" not in doc(tool("crawl", client="other", **args))
            selection = dict(result=listing["result"], id=listing["items"][0]["id"], format="json")
            csv_doc = doc(tool("read_payload", **selection))
            assert csv_doc["status"] == "ok"
            assert csv_doc["blocks"][0]["columns"] == ["Part", "Width (mm)"]
            assert csv_doc["blocks"][0]["rows"] == [["Base", "80"], ["Arm", "12"]]
            assert csv_doc["payload"]["source"] == CSV_URL
            assert csv_doc["payload"]["captured_at"] == parsed["fetched_at"]
            assert csv_doc["payload"]["parser"] == "csv"
            md = tool("read_payload", **(selection | {"format": "markdown"}))
            assert "| Base | 80 |" in md and CSV_URL in md
            refused = doc(tool("read_payload", client="other", **selection))
            assert refused["status"] == "blocked" and "scope" in refused["warnings"][0]
            linked = selection | {"id": listing["items"][1]["id"]}
            router.slots["http"].cost = "paid"
            denied = doc(tool("read_payload", **linked))
            assert denied["status"] == "blocked" and "spending" in denied["warnings"][0]
            assert source.urls == [URL] and not dns
            router.slots["http"].cost = "free"
            opaque = tool("read_payload", **linked)
            assert (
                doc(opaque)["status"] == "partial" and doc(opaque)["payload"]["parser"] == "opaque"
            )
            assert "opaque-marker" not in opaque and source.urls == [
                URL,
                "https://models.example.test/files/part-0.zip",
            ]
            assert dns == ["models.example.test"]
            key = selection["result"]
            inventory = router.payload_inventory
            inventory.parents[key] = replace(inventory.parents[key], expires=0)
            expired = doc(tool("read_payload", **selection))
            assert expired["status"] == "blocked" and "expired" in expired["warnings"][0]
            assert key not in inventory.parents
            assert len(source.urls) == 2 and len(dns) == 1
    finally:
        recorder.close()
        router.cache.close()
    rows = stats.recent(paths.stats_db)
    assert all(mark not in json.dumps(rows) for mark in ("signature", CSV_URL, "opaque-marker"))


@pytest.mark.parametrize("downloads", [None, 81])
def test_http_intent_composes_independent_sources(paths: Paths, downloads: int | None) -> None:
    evidence = dict(url=URL, name="Desk stand", collects=17)
    if downloads is not None:
        evidence["downloads"] = downloads
    html = MODEL.replace(
        "</head>",
        f'<meta property="og:title" content="Desk stand"><meta property="og:url" content="{URL}">'
        '<script type="application/json">'
        + json.dumps(
            {
                "data": {
                    "url": URL,
                    "name": "Desk stand",
                    "files": [
                        {"name": "base.stl", "id": "base-01"},
                        {"name": "arm.stl", "id": "arm-02"},
                    ],
                }
            }
        )
        + "</script></head>",
    )
    source = Source(
        EngineReply(
            "ok",
            200,
            URL,
            "text/html",
            html=html,
            captured=[
                Captured(
                    "https://models.example.test/data/detail.json",
                    200,
                    "application/json",
                    json.dumps([evidence, {"name": "Another desk", "downloads": 999}]).encode(),
                    public=True,
                )
            ],
        )
    )
    router, recorder = _core(paths, source)
    router.cache = cache.Cache(paths.cache, chains.http_only(["http"]))
    try:
        with TestClient(authenticated(router), base_url="http://localhost") as web:
            headers = {"x-fw-payload-scope": "fixture-reader"}
            args = {
                "url": URL,
                "format": "json",
                "intent": {"kind": "resource", "required": ["likes", "collects", "downloads"]},
            }
            response = web.post("/v0/fetch", headers=headers, json=args)
            parsed = doc(response.json()["blocks"][0])
            assert parsed["status"] == ("ok" if downloads else "partial")
            fields = parsed["extraction"]["fields"]
            assert fields["identity"]["value"] == "Desk stand"
            assert "html:og:title" in fields["identity"]["sources"]
            assert [(r["name"], r["id"]) for r in fields["files"]["value"]] == [
                ("base.stl", "base-01"),
                ("arm.stl", "arm-02"),
            ]
            assert fields["file_count"]["value"] == 2
            assert fields["likes"]["value"] == 0
            assert fields["collects"]["value"] == 17
            assert fields["downloads"]["value"] == downloads
            assert fields["downloads"]["state"] == ("present" if downloads else "missing")
            listing = parsed["available_on_request"]
            selection = {
                "result": listing["result"],
                "id": listing["items"][0]["id"],
                "format": "json",
            }
            denied = web.post("/v0/read_payload", json=selection)
            assert doc(denied.json()["blocks"][0])["status"] == "blocked"
            picked = web.post("/v0/read_payload", json=selection, headers=headers)
            assert doc(picked.json()["blocks"][0])["payload"]["parser"] == "json"
            hit = doc(web.post("/v0/fetch", headers=headers, json=args).json()["blocks"][0])
            assert hit["from_cache"] and hit["extraction"] == parsed["extraction"]
            assert hit["available_on_request"] == listing
            assert source.urls == [URL]
            ordinary = doc(
                web.post("/v0/fetch", headers=headers, json={"url": URL, "format": "json"}).json()[
                    "blocks"
                ][0]
            )
            assert not ordinary["from_cache"] and ordinary["status"] == "ok"
            assert source.urls == [URL, URL]
    finally:
        recorder.close()
        router.cache.close()
