"""Replay scrubbed Thingiverse API metadata through the HTTP reader."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from curl_cffi.requests import AsyncSession
from public_app import authenticated
from scrapling.fetchers import AsyncFetcher
from starlette.testclient import TestClient
from test_core import REPO_ROOT, _core
from test_payloads import doc

from frankenweb import chains, routes
from frankenweb.engines.base import EngineContext
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.paths import Paths
from frankenweb.routes import thingiverse as tv
from frankenweb.routes.thingiverse import API, SITE

FIXTURES = REPO_ROOT / "tests/routes/fixtures"
FILES = f"{API}/things/5141773/files"
FILE = f"{API}/files/11105949"
PUBLIC = f"{SITE}/download:11105949"
ZIP = f"{SITE}/thing:5141773/zip"
CDN = "https://cdn.thingiverse.com/redacted/file.stl"
TOKEN = "fake-thingiverse-credential"


@pytest.fixture(autouse=True)
def _no_challenge_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tv, "CHALLENGE_RETRY_S", 0.0)


def _mock_http(monkeypatch: pytest.MonkeyPatch, get) -> None:
    async def fetch_api(target: str, *, follow_redirects: bool, **opts):
        reply = await get(None, target, allow_redirects=follow_redirects, **opts)
        reply.status = reply.status_code
        return reply

    monkeypatch.setattr(AsyncFetcher, "get", fetch_api)
    monkeypatch.setattr(AsyncSession, "get", get)


@pytest.fixture
def reader(paths: Paths, monkeypatch: pytest.MonkeyPatch):
    engine = HttpEngine(EngineContext("scrapling-http", "test"))
    router, recorder = _core(paths, engine)
    router.tokens.set(b"fake-vault")
    monkeypatch.setattr(router.tokens, "read", lambda ref, **_: TOKEN.encode())
    router.chains = chains.load(replace(paths, defaults=REPO_ROOT), env={})
    router.routes = routes.load(router.tokens)
    with TestClient(authenticated(router)) as web:
        try:
            yield web
        finally:
            recorder.close()


@pytest.mark.parametrize(
    "url", [PUBLIC, FILE, f"{FILE}/download", f"{API}/v2/files/11105949/download"]
)
def test_file_download_reuses_the_router_payload(reader, monkeypatch: pytest.MonkeyPatch, url: str):
    captured = (FIXTURES / "thingiverse-api-file.json").read_bytes()
    metadata = json.loads(captured)
    body = b"\x00" * metadata["size"]
    calls = []

    async def get(client, target: str, **opts):
        calls.append(target)
        assert opts["allow_redirects"] is False
        headers = opts.get("headers", {})
        assert headers.get("Authorization") == (None if target == CDN else f"Bearer {TOKEN}")
        # Issue 132: the CDN challenges the plain app client, so the file goes
        # through the engine's browser-like request without the app user agent.
        if target == CDN:
            assert opts.get("impersonate") == "chrome" and "User-Agent" not in headers
        assert "cookies" not in opts
        if target == FILE:
            opts["content_callback"](captured)
            return SimpleNamespace(
                status_code=200, headers={"content-type": "application/json"}, url=target
            )
        if target == f"{FILE}/download":
            return SimpleNamespace(status_code=302, headers={"location": CDN}, url=target)
        assert target == CDN
        opts["content_callback"](body)
        return SimpleNamespace(
            status_code=200, headers={"content-type": "application/sla"}, url=target
        )

    _mock_http(monkeypatch, get)
    response = reader.post("/v0/fetch", json={"url": url, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert result["status"] == "ok", (result["warnings"], result["tiers_tried"], calls)
    assert result["final_url"] == url
    listing = result["available_on_request"]
    [item] = listing["items"]
    assert (item["name"], item["size"]) == (metadata["name"], metadata["size"])
    arguments = {"result": listing["result"], "id": item["id"], "format": "json"}
    selection = reader.post("/v0/read_payload", json=arguments)
    selected = doc(selection.json()["blocks"][0])
    assert selected["status"] == "ok"
    link = selected["download"]["url"]
    assert reader.get(link).content == reader.get(link).content == body
    assert CDN not in response.text + selection.text and TOKEN not in response.text + selection.text
    assert calls == [FILE, f"{FILE}/download", CDN]


@pytest.mark.parametrize("url", [FILES, ZIP])
def test_zip_and_api_list_provide_the_recorded_file_links(
    reader, monkeypatch: pytest.MonkeyPatch, url: str
):
    captured = (FIXTURES / "thingiverse-api-files.json").read_bytes()

    async def get(client, target: str, **opts):
        assert target == FILES
        assert opts["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert opts["allow_redirects"] is False
        opts["content_callback"](captured)
        return SimpleNamespace(
            status_code=200, headers={"content-type": "application/json"}, url=target
        )

    _mock_http(monkeypatch, get)
    response = reader.post("/v0/fetch", json={"url": url, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert result["status"] == ("partial" if url == ZIP else "ok")
    assert ("No ZIP URL" in " ".join(result["warnings"])) == (url == ZIP)
    assert "## Files (4)" in result["markdown"]
    for row in json.loads(captured):
        assert f"[{row['name']}]({row['public_url']})" in result["markdown"]


@pytest.mark.parametrize("destination", ["https://other.example/secret", f"{CDN}?token={TOKEN}"])
def test_download_rejects_unexpected_redirects(
    reader, monkeypatch: pytest.MonkeyPatch, destination: str
):
    captured = (FIXTURES / "thingiverse-api-file.json").read_bytes()

    async def get(client, target: str, **opts):
        if target == FILE:
            opts["content_callback"](captured)
            return SimpleNamespace(
                status_code=200, headers={"content-type": "application/json"}, url=target
            )
        assert target == f"{FILE}/download"
        return SimpleNamespace(status_code=302, headers={"location": destination}, url=target)

    _mock_http(monkeypatch, get)
    response = reader.post("/v0/fetch", json={"url": PUBLIC, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert result["status"] == "error"
    assert "Unexpected Thingiverse download destination" in " ".join(result["warnings"])
    assert destination not in response.text and TOKEN not in response.text


def _cdn_challenge() -> tuple[bytes, SimpleNamespace]:
    """The Cloudflare challenge cdn.thingiverse.com sent the plain client on 2026-12-25."""
    record = json.loads((FIXTURES / "thingiverse-api-challenge-live.json").read_text())
    return record["body"].encode(), SimpleNamespace(
        status_code=403, headers=record["headers"], url=CDN
    )


@pytest.mark.parametrize("challenges", [1, 2])
def test_cdn_challenge_retries_once_then_reports_it(
    reader, monkeypatch: pytest.MonkeyPatch, challenges: int
):
    captured = (FIXTURES / "thingiverse-api-file.json").read_bytes()
    body = b"\x00" * json.loads(captured)["size"]
    calls = []

    async def get(client, target: str, **opts):
        calls.append(target)
        if target == FILE:
            opts["content_callback"](captured)
            return SimpleNamespace(
                status_code=200, headers={"content-type": "application/json"}, url=target
            )
        if target == f"{FILE}/download":
            return SimpleNamespace(status_code=302, headers={"location": CDN}, url=target)
        assert target == CDN
        if calls.count(CDN) <= challenges:
            page, reply = _cdn_challenge()
            opts["content_callback"](page)
            return reply
        opts["content_callback"](body)
        return SimpleNamespace(
            status_code=200, headers={"content-type": "application/sla"}, url=target
        )

    _mock_http(monkeypatch, get)
    response = reader.post("/v0/fetch", json={"url": PUBLIC, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert calls == [FILE, f"{FILE}/download", CDN, CDN]
    if challenges == 1:
        assert result["status"] == "ok", result["warnings"]
        assert result["available_on_request"]["items"][0]["size"] == len(body)
    else:
        assert result["status"] == "blocked"
        assert (
            "Cloudflare challenge blocked the Thingiverse CDN download (HTTP 403) after a retry"
            in " ".join(result["warnings"])
        )
    assert CDN not in response.text and TOKEN not in response.text
