import asyncio
import json
import tomllib
from types import SimpleNamespace
from typing import Any

import pytest
from curl_cffi.requests import AsyncSession
from public_app import authenticated
from routefakes import HERE, REPO, context
from scrapling.fetchers import AsyncFetcher
from starlette.testclient import TestClient
from test_core import _core
from test_payloads import doc
from test_sessions import Reader
from test_web_mcp import HEAD, rpc

from frankenweb import cache, chains, routes
from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.envelope.types import Images, Table
from frankenweb.paths import Paths
from frankenweb.routes.base import RouteResult
from frankenweb.routes.printables import API, PrintablesRoute
from frankenweb.sessions import OpSessionStore, refs_from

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


def test_mcp_printables_metadata_registers_payloads_and_stays_cached(paths: Paths) -> None:
    calls = []
    payload = json.loads(FIXTURE.read_bytes())
    payload["data"]["print"].update(
        ratingCount=0, ratingAvg="0", likesCount=1, downloadCount=2, makesCount=0, commentCount=0
    )

    class PrintablesFetcher(FakeFetcher):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            calls.append(url)
            assert url == API and opts.post_json is not None
            assert opts.post_json["variables"] == {"id": "1618268"}
            return EngineReply("ok", 200, API, raw=json.dumps(payload).encode())

    router, recorder = _core(paths, PrintablesFetcher("scrapling-http"))
    router.chains = chains.parse(tomllib.loads((REPO / "chains.toml").read_text()))
    router.cache = cache.Cache(paths.cache, router.chains)
    router.routes = routes.load()
    try:
        with TestClient(authenticated(router), base_url="http://localhost", headers=HEAD) as web:

            def tool(name: str, **args: Any) -> list[str]:
                response = rpc(web, "tools/call", name=name, client="reader", arguments=args)
                return [item["text"] for item in response[-1]["result"]["content"]]

            for _ in range(2):
                [page] = tool("crawl", urls=[BASE], format="json")
                result = doc(page)
                assert len(result["available_on_request"]["items"]) == 13
                files = result["blocks"][0]
                assert files["caption"] == "Files"
                assert len(files["rows"]) == 13
                assert files["rows"][0] == ["Improved Lid for Original Gasket - WPR.3mf", "2419390"]
            assert calls == [API]
    finally:
        recorder.close()


@pytest.mark.parametrize(
    "mode", ["download", "no-session", "turnstile", "foreign-host", "too-large"]
)
def test_printables_payload(paths: Paths, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    engine = HttpEngine(EngineContext("scrapling-http", "test"))
    router, recorder = _core(paths, engine)
    router.chains = chains.parse(tomllib.loads((REPO / "chains.toml").read_text()))
    router.routes = routes.load()
    ref = "op://example-vault/printables/storage_state"
    marker = "dummy-printables-login"
    file_url = "https://files.printables.com/model/part.3mf?signature=dummy-file-link"
    file_body = b"PK\x03\x04synthetic-file"
    cookie_domains = {
        "auth.access_token": ".printables.com",
        "auth.access_token_exp": ".printables.com",
        "auth.refresh_token": ".printables.com",
        "auth.refresh_token_exp": ".printables.com",
        "csrftoken": "api.printables.com",
        "client-uid": "www.printables.com",
        "cf_clearance": ".printables.com",
    }
    cookies = [
        dict(name=name, domain=domain, value=marker, secure=True)
        for name, domain in cookie_domains.items()
    ]
    cookies.append(dict(name="auth.access_token", domain="printables.com.example", value="foreign"))
    reader = Reader(json.dumps({"cookies": cookies}).encode())
    if mode != "no-session":
        router.sessions = OpSessionStore(refs_from({"printables": (ref, ())}), reader)
    calls = []

    async def post(url: str, **opts: Any) -> SimpleNamespace:
        assert url == API and opts["follow_redirects"] is False
        assert opts["impersonate"] is None
        variables = opts["json"]["variables"]
        if variables == {"id": "1618268"}:
            assert "Authorization" not in opts["headers"] and "cookies" not in opts
            body = FIXTURE.read_bytes()
            calls.append("metadata")
        else:
            assert mode != "no-session"
            assert variables == {"id": "6828925", "printId": "1618268", "fileType": "stl"}
            assert opts["headers"]["Authorization"] == f"Bearer {marker}"
            assert {c.name for c in opts["cookies"].jar} == set(cookie_domains) - {
                "client-uid",
                "cf_clearance",
            }
            calls.append("link")
            if mode == "turnstile":
                assert "errors { messages }" in opts["json"]["query"]
                result = {
                    "ok": False,
                    "errors": [{"messages": ["turnstile_verification_failed", marker]}],
                }
            else:
                target = (
                    "https://files.printables.com.example/f" if mode == "foreign-host" else file_url
                )
                result = {"ok": True, "output": {"link": target}}
            body = json.dumps({"data": {"getDownloadLink": result}}).encode()
        opts["content_callback"](body)
        return SimpleNamespace(status=200, url=url, headers={"content-type": "application/json"})

    async def get(client: AsyncSession, url: str, **opts: Any) -> SimpleNamespace:
        assert mode in {"download", "too-large"} and url == file_url
        assert opts["allow_redirects"] is False
        assert "cookies" not in opts and "headers" not in opts
        calls.append("file")
        if mode == "too-large":
            from curl_cffi import CurlECode
            from curl_cffi.requests.exceptions import RequestException

            raise RequestException("too large", CurlECode.FILESIZE_EXCEEDED)
        opts["content_callback"](file_body)
        return SimpleNamespace(
            status_code=200, url=url, headers={"content-type": "application/octet-stream"}
        )

    monkeypatch.setattr(AsyncFetcher, "post", staticmethod(post))
    monkeypatch.setattr(AsyncSession, "get", get)
    try:
        with TestClient(authenticated(router)) as web:
            crawl = web.post("/v0/fetch", json={"url": BASE, "format": "json"})
            listing = doc(crawl.json()["blocks"][0])["available_on_request"]
            args = {"result": listing["result"], "id": listing["items"][0]["id"], "format": "json"}
            assert reader.reads == [] and calls == ["metadata"]
            denied = web.post(
                "/v0/read_payload", json=args, headers={"X-FW-Payload-Scope": "other"}
            )
            assert doc(denied.json()["blocks"][0])["status"] == "blocked"
            assert calls == ["metadata"]
            response = web.post("/v0/read_payload", json=args)
            selected = doc(response.json()["blocks"][0])
            assert marker not in response.text and "dummy-file-link" not in response.text
            if mode == "download":
                assert selected["status"] == "ok"
                assert web.get(selected["download"]["url"]).content == file_body
                assert calls == ["metadata", "link", "file"]
            else:
                assert selected["status"] == "blocked" and not selected.get("download")
                warning, expected_calls = {
                    "no-session": ("Printables login is needed. Run /web:login printables.", []),
                    "turnstile": (
                        "Printables requires Turnstile verification. "
                        "Download the file on Printables.",
                        ["link"],
                    ),
                    "foreign-host": ("Printables did not return a file.", ["link"]),
                    "too-large": ("File exceeds the 100 MB download limit", ["link", "file"]),
                }[mode]
                assert selected["warnings"] == [warning]
                assert calls == ["metadata", *expected_calls]
            assert reader.reads == ([] if mode == "no-session" else [ref])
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


@pytest.mark.parametrize("url", [BASE + "/remixes", "https://example.com/model/1618268"])
def test_target_rejects_other_pages(url: str) -> None:
    assert PrintablesRoute().target(url) is None


def test_search_page() -> None:
    url = "https://printables.com/search/models/?q=pcb%20clamp&page=2&ordering=latest&hasMake=1&other=x"
    target = PrintablesRoute().target(url)
    assert target and target.startswith("https://www.printables.com/search/models?")
    # Public search response, trimmed to one item and anonymized.
    item = {
        "id": "742392",
        "name": "Versatile PCB Clamp and Holder",
        "slug": "versatile-pcb-clamp-and-holder",
        "ratingAvg": "5.0000000000",
        "ratingCount": 6,
        "likesCount": 83,
        "downloadCount": 340,
        "makesCount": 8,
        "datePublished": "2024-01-28T21:25:55.155158+00:00",
        "user": {"publicUsername": "Maker"},
    }
    body = json.dumps({"data": {"searchPrints2": {"items": [item], "totalCount": 46}}}).encode()
    fetcher = FakeFetcher("http", reply=EngineReply("ok", 200, API, raw=body))
    result = asyncio.run(PrintablesRoute().run(context(target, fetcher=fetcher)))
    assert fetcher.calls == [API]
    post = fetcher.opts[0].post_json
    assert post and post["variables"] == {
        "query": "pcb clamp",
        "limit": 20,
        "offset": 20,
        "ordering": "latest",
        "hasMake": True,
    }
    assert result.status == "ok" and "46 models" in result.title
    assert (
        "[Versatile PCB Clamp and Holder](https://www.printables.com/model/742392-versatile-pcb-clamp-and-holder)"
        in result.markdown
    )
    assert (
        "Maker | 2024-01-28 | Rating: 5.00 (6) | Likes: 83 | Downloads: 340 | Makes: 8"
        in result.markdown
    )
    assert "page=3" in result.markdown and "ordering=latest" in result.markdown
    assert result.warnings == ["Unsupported Printables parameter: other"]


def test_model_statistics() -> None:
    model = {
        "name": "3D BENCHY",
        "likesCount": 23281,
        "downloadCount": 623612,
        "makesCount": 9196,
        "ratingAvg": "4.9408437426",
        "ratingCount": 4243,
        "commentCount": 9912,
    }
    body = json.dumps({"data": {"print": model}}).encode()
    fetcher = FakeFetcher("http", reply=EngineReply("ok", 200, API, raw=body))
    result = asyncio.run(PrintablesRoute().run(context(BASE, fetcher=fetcher)))
    assert (
        "Rating: 4.94 (4243) | Likes: 23281 | Downloads: 623612 | Makes: 9196 | Comments: 9912"
        in result.markdown
    )


@pytest.mark.parametrize("more", [False, True])
def test_comments_with_replies(more: bool) -> None:
    target = PrintablesRoute().target(
        "https://printables.com/model/742392-clamp/comments?page=2&limit=1"
    )
    assert target == "https://www.printables.com/model/742392/comments?page=2&limit=1"
    # Trimmed response with usernames and free text replaced.
    thread = {
        "author": {"publicUsername": "Maker"},
        "created": "2024-01-30T17:28:32.865516+00:00",
        "text": "Which material?",
        "replies": [
            {
                "author": {"publicUsername": "Designer"},
                "created": "2024-01-30T18:14:54.302307+00:00",
                "text": "PLA",
            }
        ],
    }
    comments = [thread]
    if more:
        comments.append({"text": "Next thread"})
    data = {"print": {"name": "Clamp", "commentCount": 9}, "printComments": comments}
    fetcher = FakeFetcher(
        "http", reply=EngineReply("ok", 200, API, raw=json.dumps({"data": data}).encode())
    )
    result = asyncio.run(PrintablesRoute().run(context(target, fetcher=fetcher)))
    post = fetcher.opts[0].post_json
    assert post and post["variables"] == {"id": "742392", "limit": 2, "offset": 1}
    assert result.status == "ok" and "9 comments" in result.title
    assert "**Maker** (2024-01-30)\n\nWhich material?" in result.markdown
    assert "**Reply by Designer** (2024-01-30)\n\nPLA" in result.markdown
    assert "Next thread" not in result.markdown
    assert ("page=3" in result.markdown) == more


@pytest.mark.parametrize("host", ["printables.com", "www.printables.com"])
def test_search_chain_empty_results(host: str) -> None:
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=EngineReply(
            "ok", 200, API, raw=b'{"data":{"searchPrints2":{"items":[],"totalCount":0}}}'
        ),
    )
    runner = chains.Runner(
        chains.parse(tomllib.loads((REPO / "chains.toml").read_text())),
        {"scrapling-http": chains.Slot(fetcher, "free")},
        None,
        env={},
        routes=routes.load(),
    )
    url = f"https://{host}/search/models?q=clamp&sort=rating&category=2&printerIds=3,4&limit=0"
    result = asyncio.run(runner.run(url, 5))
    assert result.status == "ok" and "0 models" in result.markdown
    assert "Next page" not in result.markdown
    assert any("limit" in warning for warning in result.warnings)
    assert fetcher.calls == [API]
    post = fetcher.opts[0].post_json
    assert post and post["variables"] == {
        "query": "clamp",
        "limit": 20,
        "offset": 0,
        "ordering": "rating",
        "categoryId": "2",
        "printerIds": [3, 4],
    }


@pytest.mark.parametrize("path", ["search/models?q=clamp", "model/3161/comments"])
def test_missing_listing_falls_back(path: str) -> None:
    fetcher = FakeFetcher("http", reply=EngineReply("ok", 200, API, raw=b'{"data":{}}'))
    result = asyncio.run(
        PrintablesRoute().run(context("https://printables.com/" + path, fetcher=fetcher))
    )
    assert result.status == "failed"


def _read(url: str, data: dict[str, Any], *, errors: bool = False) -> RouteResult:
    payload: dict[str, Any] = {"data": data}
    if errors:
        payload["errors"] = [{"message": "example"}]
    fetcher = FakeFetcher(
        "http", reply=EngineReply("ok", 200, API, raw=json.dumps(payload).encode())
    )
    return asyncio.run(PrintablesRoute().run(context(url, fetcher=fetcher)))


def test_zero_ratings() -> None:
    result = _read(BASE, {"print": {"name": "Clamp", "ratingCount": 0, "ratingAvg": "0"}})
    assert "Rating: unrated (0)" in result.markdown


SEARCH = "https://www.printables.com/search/models?q=clamp"


def test_capped_search_total() -> None:
    item = {"name": "Clamp", "id": "1"}
    result = _read(SEARCH, {"searchPrints2": {"items": [item], "totalCount": 10000}})
    assert "10000+ models" in result.title


@pytest.mark.parametrize("page,total", [(1, 46), (101, 46), (501, 0), (1, 0)])
def test_empty_search_page(page: int, total: int) -> None:
    result = _read(f"{SEARCH}&page={page}", {"searchPrints2": {"items": [], "totalCount": total}})
    assert result.status == "ok"
    assert ("0 models" in result.title) == (page == 1 and total == 0)
    assert bool(result.warnings) == result.no_cache == (page > 1 or total > 0)
    assert "Next page" not in result.markdown


def test_missing_model_with_empty_comments() -> None:
    result = _read(BASE + "/comments", {"print": None, "printComments": []})
    assert result.status == "failed"


@pytest.mark.parametrize("page,total", [(1, 9912), (2, 0), (1, 0)])
def test_empty_comments_page(page: int, total: int) -> None:
    result = _read(
        f"{BASE}/comments?page={page}",
        {"print": {"name": "Clamp", "commentCount": total}, "printComments": []},
    )
    assert result.status == "ok"
    assert ("0 comments" in result.title) == (page == 1 and total == 0)
    assert bool(result.warnings) == result.no_cache == (page > 1 or total > 0)


@pytest.mark.parametrize("bad", [None, {}, {"name": "Bad", "id": "?"}])
def test_partial_search(bad: Any) -> None:
    item = {"name": "Clamp", "id": "1"}
    result = _read(SEARCH, {"searchPrints2": {"items": [item, bad], "totalCount": 2}}, errors=True)
    assert result.status == "ok" and "Clamp" in result.markdown and result.no_cache
    (warning,) = result.warnings
    assert "GraphQL" in warning and "search row" in warning and "ratingCount" in warning
    assert "commentCount" not in warning


@pytest.mark.parametrize(
    "threads,gap",
    [
        ([None], "invalid comment"),
        ([{"text": "Thread", "replies": None}], "replies"),
        ([{"text": "Thread", "replies": [None]}], "reply"),
        ([{"text": "Thread"}], "replies"),
        (None, "comments"),
    ],
)
def test_partial_comments(threads: Any, gap: str) -> None:
    result = _read(
        BASE + "/comments",
        {"print": {"name": "Clamp", "commentCount": 1}, "printComments": threads},
    )
    assert result.status == "ok" and result.no_cache
    assert gap in " ".join(result.warnings)


def test_invalid_comment_does_not_move_lookahead_to_current_page() -> None:
    data = {
        "print": {"name": "Clamp", "commentCount": 2},
        "printComments": [None, {"text": "Next", "replies": []}],
    }
    result = _read(BASE + "/comments?limit=1", data)
    assert "Next page" in result.markdown and "**Unknown author**" not in result.markdown
    assert result.no_cache


def test_partial_model_retains_files() -> None:
    result = _read(BASE, json.loads(FIXTURE.read_bytes())["data"], errors=True)
    assert result.status == "ok" and result.no_cache
    assert result.discovered and len(result.discovered.candidates) == 13
    assert isinstance(result.blocks[0], Table)
    (warning,) = result.warnings
    assert "GraphQL" in warning and "commentCount" in warning and "likesCount" in warning


@pytest.mark.parametrize("comments", [True, False])
def test_missing_listing_count(comments: bool) -> None:
    if comments:
        result = _read(
            BASE + "/comments",
            {"print": {"name": "Clamp"}, "printComments": [{"text": "Good", "replies": []}]},
        )
    else:
        result = _read(SEARCH, {"searchPrints2": {"items": [{"name": "Good", "id": "1"}]}})
    assert result.status == "ok" and "Good" in result.markdown and result.no_cache
    assert ("commentCount" if comments else "totalCount") in " ".join(result.warnings)


def test_graphql_errors_alone_prevent_caching() -> None:
    result = _read(SEARCH, {"searchPrints2": {"items": [], "totalCount": 0}}, errors=True)
    assert result.no_cache and "GraphQL" in result.warnings[0]


@pytest.mark.parametrize("url", [SEARCH, BASE, BASE + "/comments"])
def test_graphql_errors_without_usable_data(url: str) -> None:
    result = _read(url, {}, errors=True)
    assert result.status == "failed" and result.no_cache
    assert "GraphQL" in result.warnings[0]
