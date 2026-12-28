"""Capture-local MakerWorld downloads through the HTTP reader, with no network."""

import json
from dataclasses import replace

import pytest
from curl_cffi.requests import AsyncSession
from public_app import authenticated
from starlette.testclient import TestClient
from test_core import REPO_ROOT, _core
from test_payloads import doc
from test_sessions import Reader

from frankenweb import chains, routes
from frankenweb.engines.base import EngineContext
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.paths import Paths
from frankenweb.sessions import OpSessionStore, refs_from

ORIGIN = "https://makerworld.com"
DESIGN = ORIGIN + "/api/v1/design-service/design/3364240/model"
INSTANCE = ORIGIN + "/api/v1/design-service/instance/123/f3mf?type=download"
DEFAULT_INSTANCE = INSTANCE.replace("/123/", "/3825611/")
CDN = "https://makerworld.bblmw.com/model/plate.3mf?at=dummy-capability&key=dummy-key"
COOKIE = "dummy-makerworld-cookie"
REF = "op://example-vault/makerworld/storage_state"
THREE_MF = b"PK\x03\x04synthetic-3mf-file"
STL = b"solid test\nendsolid test\n"


@pytest.fixture
def reader(paths: Paths):
    engine = HttpEngine(EngineContext("scrapling-http", "test"))
    router, recorder = _core(paths, engine)
    router.chains = chains.load(replace(paths, defaults=REPO_ROOT), env={})
    router.routes = routes.load()
    vault = Reader(
        json.dumps(
            {
                "cookies": [
                    {"name": "token", "value": COOKIE, "domain": "bambulab.com"},
                    {"name": "refreshToken", "value": "dummy-refresh", "domain": "bambulab.com"},
                    {"name": "token", "value": "foreign", "domain": ".bblmw.com"},
                ]
            }
        ).encode()
    )
    with TestClient(authenticated(router)) as web:
        try:
            yield router, web, vault
        finally:
            recorder.close()


@pytest.mark.parametrize("url", [DESIGN, INSTANCE])
def test_missing_session_blocks_before_the_site_is_called(reader, monkeypatch, url: str) -> None:
    _, web, _ = reader

    async def unexpected(*args, **kwargs):
        pytest.fail("A logged-out request reached MakerWorld")

    monkeypatch.setattr(AsyncSession, "get", unexpected)
    response = web.post("/v0/fetch", json={"url": url, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert result["status"] == "blocked"
    assert "/web:login makerworld" in " ".join(result["warnings"])
    assert all("fetched logged out" not in warning for warning in result["warnings"])
    assert not result.get("available_on_request")


@pytest.mark.parametrize(
    "mode",
    [
        "direct",
        "redirect",
        "json",
        "default-instance",
        "foreign-redirect",
        "denied-401",
        "denied-403",
        "legacy",
    ],
)
def test_signed_in_download_is_offered_as_a_caller_scoped_payload(
    reader, monkeypatch, mode
) -> None:
    from types import SimpleNamespace

    router, web, vault = reader
    if mode == "legacy":
        vault = Reader(
            json.dumps(
                {"cookies": [{"name": "token", "value": COOKIE, "domain": ".makerworld.com"}]}
            ).encode()
        )
    router.sessions = OpSessionStore(refs_from({"makerworld": (REF, ())}), vault)
    direct = mode in {"direct", "legacy"}
    url = DESIGN if mode == "default-instance" else INSTANCE
    details = DESIGN.removesuffix("/model")
    seen = []

    async def fetch(client, target: str, **opts):
        seen.append(target)
        assert opts["allow_redirects"] is False
        if target in {url, DEFAULT_INSTANCE}:
            [cookie] = list(opts["cookies"].jar)
            assert (cookie.name, cookie.value) == ("token", COOKIE)
            if mode == "legacy":
                assert "headers" not in opts
            else:
                assert cookie.domain == "makerworld.com" and cookie.secure
                assert opts["headers"] == {"Authorization": f"Bearer {COOKIE}"}
        else:
            assert target in {CDN, details}
            assert "cookies" not in opts
            assert "headers" not in opts
        status = 200
        headers = {"content-type": "application/octet-stream"}
        body = THREE_MF
        if mode == "default-instance" and target == details:
            headers["content-type"] = "application/json"
            body = (REPO_ROOT / "tests/fixtures/makerworld-design.json").read_bytes()
        elif target in {url, DEFAULT_INSTANCE}:
            if direct:
                headers["content-disposition"] = "attachment; filename*=UTF-8''test%20part.stl"
                body = STL
            elif mode.startswith("denied-"):
                status, body = int(mode.rsplit("-", 1)[-1]), COOKIE.encode()
            elif mode in {"json", "default-instance"}:
                headers["content-type"] = "application/json"
                body = json.dumps({"url": CDN, "name": "plate.3mf"}).encode()
            else:
                status, body = 302, b""
                headers["location"] = CDN if mode == "redirect" else "https://wrong.example/file"
        opts["content_callback"](body)
        return SimpleNamespace(status_code=status, headers=headers, url=target)

    monkeypatch.setattr(AsyncSession, "get", fetch)
    response = web.post("/v0/fetch", json={"url": url, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert vault.reads == [REF]
    assert all(secret not in response.text for secret in (COOKIE, "dummy-capability", "dummy-key"))
    if mode.startswith("denied-"):
        assert seen == [url] and not result.get("available_on_request")
        assert result["status"] == "blocked"
        warning = " ".join(result["warnings"])
        assert f"HTTP {mode.rsplit('-', 1)[-1]}" in warning
        assert ("fresh import" in warning) == (mode == "denied-401")
        assert router.sessions.status()[0]["status"] == (
            "saved" if mode == "denied-401" else "loaded"
        )
        return
    if mode == "foreign-redirect":
        assert seen == [url] and not result.get("available_on_request")
        assert result["status"] == "error"
        return
    assert result["status"] == "ok"
    assert result["final_url"] == url
    assert not result["markdown"] and not result["blocks"]
    listing = result["available_on_request"]
    [item] = listing["items"]
    name = "test part.stl" if direct else "plate.3mf"
    media = "model/stl" if direct else "model/3mf"
    size = len(STL if direct else THREE_MF)
    assert (item["name"], item["size"], item["content_type"]) == (name, size, media)
    args = {"result": listing["result"], "id": item["id"], "format": "json"}

    def select(**kwargs) -> dict:
        return doc(web.post("/v0/read_payload", json=args, **kwargs).json()["blocks"][0])

    assert select(headers={"X-FW-Payload-Scope": "other"})["status"] == "blocked"
    selected = select()
    assert selected["status"] == "ok"
    download = selected["download"]
    assert (download["filename"], download["size"], download["content_type"]) == (name, size, media)
    assert selected["payload"]["source"] == url
    assert COOKIE not in download["url"] and "dummy-capability" not in download["url"]
    response = web.get(download["url"])
    assert response.status_code == 200
    assert response.content == (STL if direct else THREE_MF)
    assert response.headers["content-length"] == str(size)
    assert response.headers["content-type"] == media
    assert response.headers["content-disposition"].startswith("attachment; filename*=UTF-8''")
    assert web.get(download["url"]).content == response.content
    if mode == "default-instance":
        assert seen == [details, DEFAULT_INSTANCE, CDN]
    else:
        assert seen == ([url] if direct else [url, CDN])
    vault._loaded = False
    assert select()["status"] == "blocked"
    assert web.get(download["url"]).status_code == 404


def test_non_file_warning_reports_only_safe_response_metadata(reader, monkeypatch) -> None:
    from types import SimpleNamespace

    router, web, vault = reader
    router.sessions = OpSessionStore(refs_from({"makerworld": (REF, ())}), vault)

    async def fetch(client, target, **opts):
        assert target == INSTANCE
        opts["content_callback"](
            json.dumps(
                {
                    "code": 1,
                    "captchaId": "dummy-challenge",
                    "details": {"nestedField": CDN},
                    CDN: COOKIE,
                    COOKIE: "dummy-value",
                }
            ).encode()
        )
        return SimpleNamespace(
            status_code=200,
            headers={"content-type": f"application/json; private={COOKIE}"},
            url=target,
        )

    monkeypatch.setattr(AsyncSession, "get", fetch)
    response = web.post("/v0/fetch", json={"url": INSTANCE, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert result["status"] == "error"
    assert not result.get("available_on_request")
    assert result["warnings"] == [
        "makerworld-download: MakerWorld did not return a model file "
        "(HTTP 200, content type application/json, JSON keys captchaId, code, details)"
    ]
    assert all(secret not in response.text for secret in (COOKIE, CDN, "dummy-challenge"))


@pytest.mark.parametrize(("url", "status"), [(DESIGN, 200), (INSTANCE, 403)])
def test_json_login_error_is_blocked(reader, monkeypatch, url: str, status: int) -> None:
    from types import SimpleNamespace

    router, web, vault = reader
    router.sessions = OpSessionStore(refs_from({"makerworld": (REF, ())}), vault)

    async def fetch(client, target, **opts):
        if target == DESIGN.removesuffix("/model"):
            opts["content_callback"](
                (REPO_ROOT / "tests/fixtures/makerworld-design.json").read_bytes()
            )
            return SimpleNamespace(
                status_code=200, headers={"content-type": "application/json"}, url=target
            )
        assert target == (DEFAULT_INSTANCE if url == DESIGN else INSTANCE)
        opts["content_callback"](b'{"code":1,"error":"Please log in to download models."}')
        return SimpleNamespace(
            status_code=status, headers={"content-type": "application/json"}, url=target
        )

    monkeypatch.setattr(AsyncSession, "get", fetch)
    response = web.post("/v0/fetch", json={"url": url, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert result["status"] == "blocked"
    assert not result.get("available_on_request")
    [warning] = result["warnings"]
    assert "Please log in to download models." in warning
    assert f"HTTP {status}, content type application/json, JSON keys code, error" in warning
    assert "/web:login makerworld" in warning


def test_large_download_explains_the_reported_size(reader, monkeypatch) -> None:
    from curl_cffi import CurlECode, CurlOpt
    from curl_cffi.requests import Response
    from curl_cffi.requests.exceptions import RequestException

    router, web, vault = reader
    router.sessions = OpSessionStore(refs_from({"makerworld": (REF, ())}), vault)

    async def oversized(client, url, **opts):
        assert client.curl_options[CurlOpt.MAXFILESIZE_LARGE] == 100_000_000
        response = Response()
        response.headers["content-length"] = "125000000"
        raise RequestException("file too large", CurlECode.FILESIZE_EXCEEDED, response)

    monkeypatch.setattr(AsyncSession, "get", oversized)
    response = web.post("/v0/fetch", json={"url": INSTANCE, "format": "json"})
    result = doc(response.json()["blocks"][0])
    assert result["status"] == "error"
    assert "100 MB download limit (reported size 125,000,000 bytes)" in result["warnings"][0]
    assert not result.get("available_on_request")


def test_api_details_and_profile_preview_keep_the_default_chain(reader) -> None:
    router, _, _ = reader
    for url in (
        DESIGN.removesuffix("/model"),
        INSTANCE.replace("type=download", "type=preview"),
    ):
        assert router.chains.site_for(url) is None


@pytest.mark.parametrize(
    "path",
    [
        "/en/models/3364240",
        "/models/123-test",
        "/en/search/models?keyword=pcb+clamp",
        "/search/models?keyword=test",
    ],
)
def test_public_pages_have_no_download_session(reader, path: str) -> None:
    router, _, _ = reader
    url = ORIGIN + path
    site = router.chains.site_for(url)
    assert site and site.browser == "playwright-page" and not site.session
    assert router.routes[site.route].target(url) == url
