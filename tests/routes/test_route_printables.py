import asyncio
import json
import tomllib
from types import SimpleNamespace
from typing import Any

import pytest
from public_app import authenticated
from routefakes import HERE, REPO, context
from scrapling.fetchers import AsyncFetcher
from starlette.testclient import TestClient
from test_core import _core
from test_payloads import doc
from test_web_mcp import HEAD, rpc

from frankenweb import chains, routes
from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.envelope.types import Images, Table
from frankenweb.paths import Paths
from frankenweb.routes.printables import API, PrintablesRoute

BASE = "https://www.printables.com/model/1618268"
FIXTURE = HERE / "printables-model.json"


@pytest.mark.parametrize("suffix", ["", "/files"])
def test_crawl_model_and_files(suffix: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def post(url: str, **kwargs: Any) -> SimpleNamespace:
        calls.append(url)
        assert kwargs["json"]["variables"] == {"id": "1618268"}
        assert "print(id: $id)" in kwargs["json"]["query"]
        assert kwargs["impersonate"] is None and kwargs["stealthy_headers"] is False
        assert kwargs["follow_redirects"] is False
        assert "cookies" not in kwargs
        body = FIXTURE.read_bytes()
        assert kwargs["content_callback"](body) == len(body)
        return SimpleNamespace(status=200, url=url, headers={"content-type": "application/json"})

    monkeypatch.setattr(AsyncFetcher, "post", staticmethod(post))
    engine_id = "scrapling-http"
    runner = chains.Runner(
        chains.parse(tomllib.loads((REPO / "chains.toml").read_text())),
        {engine_id: chains.Slot(HttpEngine(EngineContext(engine_id, "0.5.1")), "free")},
        None,
        env={},
        routes=routes.load(),
    )
    result = asyncio.run(runner.run(BASE + "-improved-lid" + suffix, 5))
    assert result.status == "ok"
    assert result.final_url == BASE + suffix
    assert "Improved Lid" in result.title
    assert "**Author:** ModelAuthor" in result.markdown
    assert "**Tags:**" in result.markdown
    assert "Print the clasps vertically" in result.markdown
    files, images = result.blocks
    assert isinstance(files, Table) and len(files.rows) == 13
    assert files.rows[0] == ["Improved Lid for Original Gasket - WPR.3mf", "2419390"]
    assert isinstance(images, Images) and len(images.items) == 17
    assert (
        images.items[0].src == "https://media.printables.com/media/prints/100/images/0/example.jpg"
    )
    assert calls == [API]
    assert result.discovered and len(result.discovered.candidates) == 13


def test_mcp_fetches_printables_bytes_on_request(paths: Paths) -> None:
    signed = "https://files.printables.com/media/prints/100/lid.3mf?token=fixture-signature"
    body = b"PK\x03\x04fixture"
    calls = []

    class PrintablesFetcher(FakeFetcher):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            calls.append(url)
            assert not opts.cookies and not opts.follow_redirects
            if url == signed:
                assert opts.max_bytes == 100_000_000 and opts.want == {"raw"}
                return EngineReply("ok", 200, signed, "application/octet-stream", raw=body)
            assert url == API and opts.post_json is not None
            if opts.post_json["variables"] == {"id": "1618268"}:
                return EngineReply("ok", 200, API, raw=FIXTURE.read_bytes())
            assert "getDownloadLink" in opts.post_json["query"]
            assert opts.post_json["variables"] == {
                "id": "6828925",
                "printId": "1618268",
                "fileType": "stl",
            }
            response = {"data": {"getDownloadLink": {"ok": True, "output": {"link": signed}}}}
            return EngineReply("ok", 200, API, raw=json.dumps(response).encode())

    router, recorder = _core(paths, PrintablesFetcher("scrapling-http"))
    router.chains = chains.parse(tomllib.loads((REPO / "chains.toml").read_text()))
    router.routes = routes.load()
    try:
        with TestClient(authenticated(router), base_url="http://localhost", headers=HEAD) as web:

            def tool(name: str, **args: Any) -> list[str]:
                response = rpc(web, "tools/call", name=name, client="reader", arguments=args)
                return [item["text"] for item in response[-1]["result"]["content"]]

            [page] = tool("crawl", urls=[BASE], format="json")
            listing = doc(page)["available_on_request"]
            assert calls == [API] and len(listing["items"]) == 13
            assert listing["items"][0]["name"] == "Improved Lid for Original Gasket - WPR.3mf"
            web.headers["x-forwarded-proto"] = "https"
            markdown, raw = tool(
                "read_payload",
                result=listing["result"],
                id=listing["items"][0]["id"],
                format=["markdown", "json"],
            )
            assert calls == [API, API, signed]
            assert "fixture-signature" not in markdown + raw
            download = doc(raw)["download"]
            assert download["url"].startswith("https://download:")
            assert download["size"] == len(body) and download["content_type"] == "model/3mf"
            assert download["curl"] in markdown
            assert web.get(download["url"]).content == body
            assert web.get(download["url"]).status_code == 404
    finally:
        recorder.close()


def test_sliced_file_settings() -> None:
    data = json.loads(FIXTURE.read_bytes())
    data["data"]["print"]["gcodes"] = [
        {
            "name": "example.bgcode",
            "fileSize": 0,
            "printer": {"name": "Example Printer"},
            "material": {"name": "PETG"},
            "layerHeight": "0.20",
            "nozzleDiameter": "0.40",
            "weight": 10,
        }
    ]
    fetcher = FakeFetcher("http", reply=EngineReply("ok", 200, API, raw=json.dumps(data).encode()))
    result = asyncio.run(PrintablesRoute().run(context(BASE, fetcher=fetcher)))
    files, settings, _ = result.blocks
    assert isinstance(files, Table) and files.rows[-1] == ["example.bgcode", "0"]
    assert isinstance(settings, Table)
    assert settings.rows == [
        ["example.bgcode", "Example Printer", "PETG", "0.20 mm", "0.40 mm", "10 g", "", ""]
    ]


@pytest.mark.parametrize("body", [b"<html>Challenge</html>", b'{"data":{"print":null}}'])
def test_invalid_or_missing_model_falls_back(body: bytes) -> None:
    fetcher = FakeFetcher("http", reply=EngineReply("ok", 200, API, raw=body))
    result = asyncio.run(PrintablesRoute().run(context(BASE, fetcher=fetcher)))
    assert result.status == "failed"


@pytest.mark.parametrize("url", [BASE + "/comments", "https://example.com/model/1618268"])
def test_target_rejects_other_pages(url: str) -> None:
    assert PrintablesRoute().target(url) is None
