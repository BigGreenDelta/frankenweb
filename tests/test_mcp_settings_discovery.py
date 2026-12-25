"""Offline Streamable HTTP discovery without any engine or settings requests."""

import json
from typing import Any

import pytest
from httpx2 import Client, Response
from starlette.testclient import TestClient

from frankenweb.core import Core, make_app
from frankenweb.launcher import Launcher
from frankenweb.mcp.access import AccessKey, verifier
from frankenweb.paths import Paths
from frankenweb.secrets import TokenHolder

LAN_URL = "http://192.0.2.10:9561"
INSTRUCTIONS = "Read pages with crawl. See skill://web/SKILL.md for formats and paging."


def client(paths: Paths) -> TestClient:
    core = Core(paths, "test", TokenHolder(), None)
    return TestClient(
        make_app(core, admin=False, bearer=AccessKey(verifier(b"synthetic"))),
        base_url="http://localhost",
        headers={
            "accept": "application/json, text/event-stream",
            "authorization": "Bearer synthetic",
        },
    )


def result(response: Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    if "application/json" in response.headers["content-type"]:
        return response.json()["result"]
    return next(
        json.loads(line[5:])["result"]
        for line in response.text.splitlines()
        if line.startswith("data:")
    )


def initialize(web: Client) -> dict[str, Any]:
    response = web.post(
        "/mcp",
        json=dict(
            jsonrpc="2.0",
            id=1,
            method="initialize",
            params=dict(
                protocolVersion="2025-11-25",
                clientInfo={"name": "reader", "version": "1"},
                capabilities={},
            ),
        ),
    )
    init = result(response)
    session = {"mcp-session-id": response.headers["mcp-session-id"]}
    initialized = web.post(
        "/mcp", headers=session, json=dict(jsonrpc="2.0", method="notifications/initialized")
    )
    assert initialized.status_code == 202
    web.headers.update(session)
    return init


def tools(web: Client, version: str = "2026-07-28") -> dict[str, dict[str, Any]]:
    headers = {"mcp-protocol-version": version}
    params: dict[str, Any] = {}
    if version == "2026-07-28":
        headers["mcp-method"] = "tools/list"
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientInfo": {"name": "reader", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    listed = result(
        web.post(
            "/mcp",
            headers=headers,
            json=dict(jsonrpc="2.0", id=2, method="tools/list", params=params),
        )
    )
    return {tool["name"]: tool for tool in listed["tools"]}


@pytest.mark.parametrize(
    "url", [LAN_URL, "https://settings.example:8443/preferences/", "http://[2001:db8::10]:9561"]
)
def test_settings_discovery(paths: Paths, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("FW_SETTINGS_URL", url)
    launcher = Launcher(paths, "localhost", 0)
    child_url = launcher._live_env()["FW_SETTINGS_URL"]
    assert child_url == url
    monkeypatch.setenv("FW_SETTINGS_URL", child_url)
    with client(paths) as configured:
        monkeypatch.delenv("FW_SETTINGS_URL")
        with client(paths) as baseline:
            plain_init = initialize(baseline)
            plain_tools = tools(baseline)
        advertised_init = initialize(configured)
        advertised_tools = tools(configured)
        assert advertised_init["serverInfo"] == {**plain_init["serverInfo"], "websiteUrl": url}
        assert advertised_init["instructions"].startswith(INSTRUCTIONS)
        assert url in advertised_init["instructions"]
        assert advertised_tools["crawl"]["description"] == (
            plain_tools["crawl"]["description"] + f"\nSettings page {url}"
        )
        advertised_tools["crawl"]["description"] = plain_tools["crawl"]["description"]
        assert advertised_tools == plain_tools
        assert len(plain_tools) == 10
        assert all("outputSchema" not in tool for tool in plain_tools.values())


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "/settings",
        "ftp://settings.example",
        "http:///settings.example",
        "http://user:password@settings.example",
        "http://settings.example?",
        "http://settings.example#details",
        "http://settings.example:65536",
        "http://settings.example\n/",
        "http://settings.example/\x7f",
        "http://settings.example/%0A",
        "http://settings.example\\@example.test",
        "http://*.example:9561",
        "http://0.0.0.0:9561",
        "http://192.0.2.010:9561",
        "http://192.0.2:9561",
        "http://0xc000020a:9561",
        "http://[0:0:0:0:0:0:0:0]:9561",
    ],
)
def test_settings_discovery_omits_unusable_urls(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("FW_SETTINGS_URL", raising=False)
    else:
        monkeypatch.setenv("FW_SETTINGS_URL", value)
    monkeypatch.setenv("FW_SETTINGS_ORIGINS", LAN_URL)
    with client(paths) as web:
        init = initialize(web)
        modern_description = tools(web)["crawl"]["description"]
        legacy_description = tools(web, "2025-11-25")["crawl"]["description"]
        assert "Settings page" not in modern_description + legacy_description
        assert "websiteUrl" not in init["serverInfo"]
        assert init["instructions"] == INSTRUCTIONS
