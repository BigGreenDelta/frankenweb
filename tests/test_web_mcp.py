"""Offline wire tests. Baseline contains public parameter names and defaults
of the eight tool signatures at the fork revision in docs/provenance.
"""

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from jsonschema import validate
from starlette.testclient import TestClient

from frankenweb import cache, chains, config, stats
from frankenweb.core import Core, make_app
from frankenweb.engines.base import EngineReply, SearchHit
from frankenweb.engines.fakes import FakeFetcher, FakeSearcher
from frankenweb.envelope.schema import SCHEMA_URI
from frankenweb.guard import Budget, BudgetGuard, Ledger
from frankenweb.mcp.access import AccessKey, verifier
from frankenweb.mcp.jobs import TASKS
from frankenweb.mcp.tools import history
from frankenweb.paths import Paths
from frankenweb.secrets import OpError, TokenHolder

URL = "https://shop.test/page"
HEAD = {"accept": "application/json, text/event-stream"}
VERSION = "2026-07-28"
TOOLS = {
    "crawl": {"urls": [URL]},
    "crawl_site": {"url": URL, "max_pages": 1},
    "search": {"query": "needle"},
    "reddit_posts": {"query": "needle", "subreddit": "testing"},
    "reddit_thread": {"post": "abcd1"},
}
BODY = "# Product\n\n" + "select this page " * 60 + "\n\n[More](https://shop.test/next)"


def reply(url: str) -> EngineReply:
    if "/api/" in url:
        post = dict(
            id="abcd1",
            title="Archived notes",
            subreddit="testing",
            selftext=BODY,
            created_utc=1600000000,
            url=URL,
        )
        return EngineReply(
            "ok",
            200,
            url,
            "application/json",
            html=json.dumps({"data": [] if "/comments/" in url else [post]}),
        )
    return EngineReply("ok", 200, url, "text/markdown", markdown=BODY)


@pytest.fixture
def router(paths: Paths) -> Iterator[Core]:
    plan = chains.http_only(["http"], min_chars=0)
    read = FakeFetcher("http", reply=reply)
    search = FakeSearcher("index", hits=[SearchHit(URL, "Hit", BODY)])
    rec = stats.Recorder(paths.stats_db)
    store = cache.Cache(paths.cache, plan)
    try:
        yield Core(
            paths,
            "test",
            TokenHolder(),
            rec,
            [read],
            chains=plan,
            cache=store,
            slots={"http": chains.Slot(read, "free"), "index": chains.Slot(search, "free")},
        )
    finally:
        rec.close()
        store.close()


@pytest.fixture
def web(router: Core) -> Iterator[TestClient]:
    with TestClient(
        make_app(router, False, bearer=AccessKey(verifier(b"synthetic"))),
        base_url="http://localhost",
        client=("127.0.0.1", 12345),
        headers={**HEAD, "authorization": "Bearer synthetic"},
    ) as client:
        yield client


def events(r: Any) -> list[dict]:
    assert r.status_code in (200, 400), r.text
    if "application/json" in r.headers["content-type"]:
        return [r.json()]
    return [
        json.loads(line[5:])
        for line in r.text.splitlines()
        if line.startswith("data:") and line[5:].strip()
    ]


def rpc(
    web: TestClient,
    method: str,
    *,
    caps: dict | None = None,
    client: str = "reader",
    meta: dict | None = None,
    **params: Any,
) -> list[dict]:
    headers = {"mcp-protocol-version": VERSION, "mcp-method": method}
    if key := params.get("name") or params.get("uri") or params.get("taskId"):
        headers["mcp-name"] = key
    params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": client, "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": caps or {},
        **(meta or {}),
    }
    return events(
        web.post(
            "/mcp", headers=headers, json=dict(jsonrpc="2.0", id=2, method=method, params=params)
        )
    )


def call(web: TestClient, name: str, **args: Any) -> dict:
    return rpc(web, "tools/call", name=name, arguments=args)[-1]["result"]


def test_reddit_failures_name_their_reason(web: TestClient, router: Core) -> None:
    """Archive offline (a 301 to itself) and the live page blocked: the warning says so."""

    def down(url: str) -> EngineReply:
        if url.startswith("https://www.reddit.com/"):
            return EngineReply("blocked", 403, url, "text/html", html="")
        return EngineReply("failed", 301, url, "text/html", html="")

    router.fetchers[0].reply = down
    posts = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing", fresh=True)["content"][0][
            "text"
        ]
    )
    assert posts["status"] == "error" and posts["warnings"] == [
        "Reddit failed: Arctic Shift archive unavailable (HTTP 301); "
        "Reddit listings and search need a Reddit session while the archive is down: "
        "run /web:login reddit"
    ]
    thread = json.loads(
        call(web, "reddit_thread", format="json", post="abcd1", fresh=True)["content"][0]["text"]
    )
    assert thread["status"] == "error" and thread["warnings"] == [
        "Reddit failed: Reddit thread page HTTP 403; Arctic Shift archive unavailable (HTTP 301)"
    ]


REDDIT_LISTING = (
    Path(__file__).parent / "routes/fixtures/reddit/listing-signed-in.json"
).read_text()
REDDIT_BLOCKED = (
    Path(__file__).parent / "routes/fixtures/reddit/listing-blocked-403.html"
).read_text()


def reddit_session(router: Core, expires: int = 4_000_000_000) -> None:
    from frankenweb.sessions import OpSessionStore, refs_from

    marker = "synthetic-reddit-marker"

    class Reader(TokenHolder):
        def read(self, ref: str) -> bytes:
            cookie = dict(name="reddit_session", domain=".reddit.com", value=marker)
            return json.dumps({"cookies": [{**cookie, "expires": expires}]}).encode()

    reader = Reader()
    reader.set(b"fake")
    router.sessions = OpSessionStore(refs_from({}, "reddit=op://test/reddit/state"), reader)


@pytest.mark.parametrize("answer", ["listing", "blocked", "too_large"])
def test_reddit_posts_send_the_saved_session(web: TestClient, router: Core, answer: str) -> None:
    reddit_session(router)
    fallback = router.fetchers[0].reply

    def reply(url: str) -> EngineReply:
        if not url.startswith("https://www.reddit.com/"):
            return fallback(url)
        if answer == "blocked":
            return EngineReply("blocked", 403, url, "text/html", raw=REDDIT_BLOCKED.encode())
        if answer == "too_large":
            return EngineReply("too_large", 200, url, "application/json")
        return EngineReply("ok", 200, url, "application/json", raw=REDDIT_LISTING.encode())

    router.fetchers[0].reply = reply
    sub = "test" if answer == "listing" else "testing"  # the fake archive's subreddit
    result = call(web, "reddit_posts", format="json", subreddit=sub, sort="top", fresh=True)
    env = json.loads(result["content"][0]["text"])
    fetcher = router.fetchers[0]
    assert fetcher.calls[0] == f"https://www.reddit.com/r/{sub}/top.json?limit=25&raw_json=1&t=week"
    sent = fetcher.opts[0]
    assert sent.cookies and [c["name"] for c in sent.cookies] == ["reddit_session"]
    assert not sent.follow_redirects
    assert all(not o.cookies for o in fetcher.opts[1:])  # never to the archive
    assert "synthetic-reddit-marker" not in json.dumps(env)
    if answer == "listing":
        assert env["status"] == "ok"
        assert env["warnings"] == ["Reddit's page held 3 of the 25 asked; more exist"]
        assert env["title"] == "r/test: top posts"
        assert "Which spool holder do you use?" in env["markdown"]
        assert len(fetcher.calls) == 1
        return
    why = {
        "blocked": "Reddit blocked the signed-in request (HTTP 403 network security)",
        "too_large": "Reddit listing too large",
    }[answer]
    assert env["status"] == "ok"
    assert env["warnings"][0] == f"signed-in Reddit listing failed ({why}); read from the archive"
    assert len(fetcher.calls) == 2
    # Two rejections in a row mark a login dead: a block twice must not.
    call(web, "reddit_posts", format="json", subreddit=sub, sort="top", fresh=True)
    assert fetcher.calls[2].startswith("https://www.reddit.com/")
    assert fetcher.opts[2].cookies  # the session was still sent the second time
    status = {
        i["site"]: i["status"]
        for i in json.loads(call(web, "site_sessions")["content"][0]["text"])["sessions"]
    }
    assert status["reddit"] != "expired"  # a block is not a dead login


def test_reddit_posts_do_not_cache_a_failed_live_listing(web: TestClient, router: Core) -> None:
    """A later call (after /web:login, or once the block lifts) must try Reddit again."""
    reddit_session(router)
    fallback = router.fetchers[0].reply
    live = {"ok": False}

    def reply(url: str) -> EngineReply:
        if not url.startswith("https://www.reddit.com/"):
            return fallback(url)
        if live["ok"]:
            raw = REDDIT_LISTING.replace('"subreddit": "test"', '"subreddit": "testing"')
            return EngineReply("ok", 200, url, "application/json", raw=raw.encode())
        return EngineReply("blocked", 403, url, "text/html", raw=REDDIT_BLOCKED.encode())

    router.fetchers[0].reply = reply
    first = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing")["content"][0]["text"]
    )
    assert "read from the archive" in first["warnings"][0]
    live["ok"] = True
    second = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing")["content"][0]["text"]
    )
    assert second["from_cache"] is False
    assert not any("archive" in w for w in second["warnings"])
    assert second["title"] == "r/testing: hot posts"
    third = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing")["content"][0]["text"]
    )
    assert third["from_cache"] is True  # a live answer is cached as before


@pytest.mark.parametrize("load", ["none", "error", "logged_out", "no_cookies"])
def test_reddit_posts_do_not_cache_without_the_live_session(
    web: TestClient, router: Core, monkeypatch: pytest.MonkeyPatch, load: str
) -> None:
    """A saved session that is not sent live (not loaded, unreadable, loaded but not
    logged in, or no www cookies, all without an expiry warning): the archive answer is
    not cached under the session key, so a fresh /web:login is used on the next call."""
    from frankenweb.sessions import Session, SessionError

    reddit_session(router)
    assert router.sessions is not None
    real_get = router.sessions.get
    broken = {"on": True}

    async def get(name: str) -> Any:
        if broken["on"]:
            if load == "error":
                raise SessionError("session unreadable")
            if load == "logged_out":
                return Session("reddit", "expired")  # not kept: expired_warning() is ""
            if load == "no_cookies":
                return Session("reddit", "logged_in", cookies=[])
            return None
        return await real_get(name)

    monkeypatch.setattr(router.sessions, "get", get)
    fallback = router.fetchers[0].reply

    def reply(url: str) -> EngineReply:
        if not url.startswith("https://www.reddit.com/"):
            return fallback(url)
        raw = REDDIT_LISTING.replace('"subreddit": "test"', '"subreddit": "testing"')
        return EngineReply("ok", 200, url, "application/json", raw=raw.encode())

    router.fetchers[0].reply = reply
    first = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing")["content"][0]["text"]
    )
    assert first["status"] == "ok" and first["title"] == "r/testing: newest posts"
    assert not any("login expired" in w for w in first["warnings"])
    assert not any(c.startswith("https://www.reddit.com/") for c in router.fetchers[0].calls)
    broken["on"] = False  # /web:login ran
    second = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing")["content"][0]["text"]
    )
    assert second["from_cache"] is False and second["title"] == "r/testing: hot posts"


def test_reddit_posts_do_not_cache_a_failure_with_a_session(
    web: TestClient, router: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archive down and the live listing blocked while a session is saved: lookup() skips
    the cache write (the no_cache path), so the next call tries again (the warning may
    name /web:login). The cache also refuses error envelopes; the spy pins lookup()."""
    reddit_session(router)
    assert router.cache is not None
    puts: list[str] = []
    real_put = router.cache.put

    def put(key: str, envelope: dict[str, Any], **kw: Any) -> Any:
        puts.append(envelope.get("status", ""))
        return real_put(key, envelope, **kw)

    monkeypatch.setattr(router.cache, "put", put)
    up = {"ok": False}
    fallback = router.fetchers[0].reply

    def reply(url: str) -> EngineReply:
        if url.startswith("https://www.reddit.com/"):
            return EngineReply("blocked", 403, url, "text/html", raw=REDDIT_BLOCKED.encode())
        if up["ok"]:
            return fallback(url)
        return EngineReply("failed", 301, url, "text/html", html="")

    router.fetchers[0].reply = reply
    first = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing")["content"][0]["text"]
    )
    assert first["status"] == "error" and first["warnings"][0].startswith("Reddit failed: ")
    assert puts == []  # lookup() did not even try to cache the failure
    up["ok"] = True
    second = json.loads(
        call(web, "reddit_posts", format="json", subreddit="testing")["content"][0]["text"]
    )
    assert second["from_cache"] is False and second["status"] == "ok"


def test_reddit_posts_name_an_expired_session(web: TestClient, router: Core) -> None:
    reddit_session(router, expires=1)
    result = call(web, "reddit_posts", format="json", subreddit="testing", fresh=True)
    env = json.loads(result["content"][0]["text"])
    assert env["warnings"][0] == "Reddit login expired: run /web:login reddit to sign in again"
    assert all(not o.cookies for o in router.fetchers[0].opts)
    assert not any(c.startswith("https://www.reddit.com/") for c in router.fetchers[0].calls)
    status = {
        i["site"]: i["status"]
        for i in json.loads(call(web, "site_sessions")["content"][0]["text"])["sessions"]
    }
    assert status["reddit"] == "expired"


REDDIT_FEED = (Path(__file__).parent / "routes/fixtures/reddit/old-feed-signed-in.html").read_text()
REDDIT_SIGNED_OUT = REDDIT_FEED.replace(" loggedin new-page", " new-page")
REDDIT_SIGN_IN = "<html><body><form action='/login'></form></body></html>"


@pytest.mark.parametrize(
    ("sort", "page"), [("new", REDDIT_SIGNED_OUT), ("new", REDDIT_SIGN_IN), ("hot", REDDIT_SIGN_IN)]
)
def test_a_dead_reddit_login_is_expired_on_the_second_refusal(
    web: TestClient, router: Core, sort: str, page: str
) -> None:
    """The refusal comes as HTTP 200. A check page in between neither counts as a
    refusal nor as a working login; a listing that was read starts the count again."""
    reddit_session(router)
    fallback = router.fetchers[0].reply
    listing = REDDIT_FEED if sort == "new" else REDDIT_LISTING
    listing = listing.replace('subreddit": "test"', 'subreddit": "testing"')
    listing = listing.replace('subreddit="test"', 'subreddit="testing"')
    shown = {"page": ""}

    def reply(url: str) -> EngineReply:
        if "reddit.com/r/" not in url:
            return fallback(url)
        return EngineReply("ok", 200, url, "text/html", raw=shown["page"].encode())

    router.fetchers[0].reply = reply

    def ask(raw: str) -> tuple[list[str], str]:
        shown["page"] = raw
        args = dict(subreddit="testing", sort=sort, fresh=True)
        env = json.loads(call(web, "reddit_posts", format="json", **args)["content"][0]["text"])
        sites = json.loads(call(web, "site_sessions")["content"][0]["text"])["sessions"]
        return env["warnings"], {i["site"]: i["status"] for i in sites}["reddit"]

    expired = "Reddit login expired: run /web:login reddit to sign in again"
    check = "<html><body>Checking you</body></html>"
    for _ in range(3):
        warnings, status = ask(check)
        assert expired not in warnings and status != "expired"
    warnings, status = ask(page)
    assert warnings[0] == expired and status != "expired"
    warnings, status = ask(listing)
    assert expired not in warnings and status != "expired"
    assert ask(page)[1] != "expired"  # the listing above restored the allowance
    assert ask(check)[1] != "expired"
    assert ask(page)[1] == "expired"
    sent = sum(bool(o.cookies) for o in router.fetchers[0].opts)
    assert ask(page)[0][0] == expired
    assert sum(bool(o.cookies) for o in router.fetchers[0].opts) == sent


REDDIT_FOUND = (
    Path(__file__).parent / "routes/fixtures/reddit/old-search-signed-in.html"
).read_text()


def test_reddit_posts_search_all_of_reddit_with_a_session(web: TestClient, router: Core) -> None:
    """A query alone: refused with the reason without a session, live with one."""

    def ask(**args: Any) -> dict:
        result = call(web, "reddit_posts", format="json", **args)
        assert not result.get("isError")
        return json.loads(result["content"][0]["text"])

    fetcher = router.fetchers[0]
    env = ask(query="bearing fit")
    assert env["status"] == "error" and env["warnings"] == [
        "Reddit failed: Search over all of Reddit needs a Reddit session: run "
        "/web:login reddit. The archive can search only with a subreddit or an author"
    ]
    env = ask()
    assert env["warnings"] == ["Reddit failed: give a subreddit, an author or a query"]
    assert fetcher.calls == []

    reddit_session(router)
    fetcher.reply = lambda url: EngineReply("ok", 200, url, "text/html", raw=REDDIT_FOUND.encode())
    env = ask(query="bearing fit", sort="new")
    assert env["status"] == "ok" and env["title"] == 'All of Reddit: "bearing fit"'
    assert "Bearing fit for a lazy susan" in env["markdown"] and env["warnings"] == []
    assert len(fetcher.calls) == 1
    assert fetcher.calls[0].startswith("https://old.reddit.com/search/?q=bearing+fit&sort=new&")
    sent = fetcher.opts[0]
    assert sent.cookies and [c["name"] for c in sent.cookies] == ["reddit_session"]


def test_reddit_dispatch(web: TestClient, router: Core) -> None:
    posts = call(
        web,
        "reddit_posts",
        format="json",
        subreddit="testing",
        author="reader",
        query="archived notes",
        limit=7,
    )
    thread = call(
        web,
        "reddit_thread",
        format="json",
        post="https://www.reddit.com/r/testing/comments/abcd1/",
        comment_limit=531,
        max_depth=9,
    )
    for result in (posts, thread):
        assert not result.get("isError")
        assert json.loads(result["content"][0]["text"])["status"] == "ok"
    calls = router.fetchers[0].calls
    # This fake answers the live thread page with Markdown, no post: the archive answers.
    assert calls[1] == "https://www.reddit.com/comments/abcd1/"
    listing, post, comments = [parse_qs(urlsplit(url).query) for url in calls[:1] + calls[2:]]
    assert (
        listing.items()
        >= {
            "author": ["reader"],
            "query": ["archived notes"],
            "subreddit": ["testing"],
            "limit": ["7"],
        }.items()
    )
    assert post["ids"] == ["abcd1"]
    assert comments["link_id"] == ["t3_abcd1"]
    assert comments["limit"] == ["531"] and comments["start_depth"] == ["9"]


def parameter(key: str, default: Any) -> dict:
    """Reconstruct the public parameter types from the offline signatures."""
    strings = {"type": "array", "items": {"type": "string"}}
    if isinstance(default, dict):
        return strings if key in ("urls", "seeds") else {"type": "string"}
    if default is None:
        kind = strings if key in ("providers", "engines", "categories") else {"type": "string"}
        return {"anyOf": [kind, {"type": "null"}], "default": None}
    return {
        "type": {bool: "boolean", int: "integer", str: "string"}[type(default)],
        "default": default,
    }


def test_catalog(web: TestClient) -> None:
    expected = json.loads(Path(__file__).with_name("mcp_baseline.json").read_text())
    tools = rpc(web, "tools/list")[-1]["result"]["tools"]
    assert {t["name"] for t in tools} == {*expected, "read_payload", "plate_search"}
    for tool in tools:
        assert "outputSchema" not in tool
        schema = tool["inputSchema"]
        props = schema["properties"]
        if tool["name"] == "read_payload":
            assert set(props) == {"result", "id", "format", "max_chars", "max_response_bytes"}
            assert set(schema["required"]) == {"result", "id", "format"}
            assert schema["type"] == "object" and schema["additionalProperties"] is False
            assert "default" not in props["format"] and SCHEMA_URI in tool["description"]
            continue
        if tool["name"] == "plate_search":
            reading = {"format", "fresh", "cursor", "max_chars", "fields", "sections"}
            assert set(props) == reading | {"max_response_bytes", "term", "sources"}
            assert set(schema["required"]) == {"term", "format"}
            assert schema["additionalProperties"] is False and SCHEMA_URI in tool["description"]
            continue
        old = expected[tool["name"]]
        if tool["name"] in TOOLS:
            old.pop("output_format", None)
            old.update(format={"required": True}, fresh=False)
            added = {"cursor", "max_chars", "fields", "sections", "max_response_bytes"}
            if tool["name"] in {"crawl", "crawl_site"}:
                added.add("intent")
            assert set(props) - old.keys() == added
            assert "default" not in props["format"] and SCHEMA_URI in tool["description"]
        else:
            assert set(props) == old.keys()
        required = {k for k, v in old.items() if isinstance(v, dict)}
        assert set(schema.get("required", [])) == required
        assert ("required" in schema) == bool(required)
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        for key, value in old.items():
            if key != "format":
                actual = {k: v for k, v in props[key].items() if k not in ("title", "description")}
                assert actual == parameter(key, value), (tool["name"], key)


def test_skills_extension(web: TestClient) -> None:
    discovery = rpc(web, "server/discover")[-1]["result"]
    assert VERSION in discovery["supportedVersions"]
    assert "io.modelcontextprotocol/skills" in discovery["capabilities"]["extensions"]
    listing = rpc(web, "skills/list")[-1]["result"]
    assert listing["resultType"] == "complete"
    skills = listing["skills"]
    assert {entry["frontmatter"]["name"] for entry in skills} == {"login", "web"}
    for entry in skills:
        uri = entry["uri"]
        lookup = rpc(web, "skills/get", uri=uri)[-1]["result"]
        assert lookup["resultType"] == "complete"
        assert lookup["skill"] == entry
        text = rpc(web, "resources/read", uri=uri)[-1]["result"]["contents"][0]["text"]
        assert entry["frontmatter"] == yaml.safe_load(text.split("---", 2)[1])
        if entry["frontmatter"]["name"] == "login":
            setup, step = text.split('4. Ask "How do you want to save the login?"', 1)
            picker, save_and_verify = step.split("5. Run the selected command", 1)
            assert (
                setup.index("0. Run `site-login capture --help`")
                < setup.index('Only after "Update"')
                < setup.index("2. Run `site-login vaults`")
            )
            assert (
                picker.index('- "Import from Firefox"')
                < picker.index('- "Start login"')
                < picker.index('- "Cancel"')
            )
            _, verify = save_and_verify.split("6. After either command saves successfully", 1)
            verify, _ = verify.split("Refreshing a login", 1)
            assert "`site_sessions`" in verify
            assert 'tool with `{"refresh": true, "site": "SITE"}`' in verify
            assert "`refresh.status` is `refreshed`, match SITE" in verify
            assert "Wait `retry_after_s` seconds (up to 60), then call once" in verify
            for status in ("rate_limited", "disabled", "locked", "unavailable"):
                assert f"- `{status}`:" in verify
            for status in ("loaded", "saved", "failed", "expired", "not saved", "unknown"):
                assert f"- `{status}`" in verify
        for result in (listing, lookup):
            assert result["ttlMs"] == 0
            assert result["cacheScope"] == "private"


def test_handshake(web: TestClient) -> None:
    request = dict(
        jsonrpc="2.0",
        id=1,
        method="initialize",
        params=dict(
            protocolVersion="2025-11-25",
            clientInfo={"name": "reader", "version": "1"},
            capabilities={},
        ),
    )
    resp = web.post("/mcp", json=request)
    assert events(resp)[-1]["result"]["serverInfo"]["name"] == "web"
    session = {"mcp-session-id": resp.headers["mcp-session-id"]}
    assert (
        web.post(
            "/mcp", headers=session, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        ).status_code
        == 202
    )
    request.update(id=2, method="tools/list", params={})
    assert len(events(web.post("/mcp", headers=session, json=request))[-1]["result"]["tools"]) == 11
    assert web.post("/mcp", headers={"mcp-session-id": "other"}, json=request).status_code == 404
    request.update(
        id=3,
        method="tools/call",
        params={
            "name": "crawl",
            "arguments": {"urls": [URL], "format": "json"},
            "_meta": {"progressToken": 0},
        },
    )
    frames = events(web.post("/mcp", headers=session, json=request))
    assert frames[0]["params"]["progressToken"] == 0
    assert json.loads(frames[-1]["result"]["content"][0]["text"])["status"] == "ok"


@pytest.mark.parametrize("name", TOOLS)
def test_read(web: TestClient, router: Core, name: str) -> None:
    args = TOOLS[name]
    schema = json.loads(
        rpc(web, "resources/read", uri=SCHEMA_URI)[-1]["result"]["contents"][0]["text"]
    )
    missing = call(web, name, **args)
    assert missing["isError"] and "markdown" in missing["content"][0]["text"]
    first = call(web, name, **args, format="json", max_chars=16)
    assert "structuredContent" not in first and len(first["content"]) == 1
    doc = json.loads(first["content"][0]["text"])
    validate(doc, schema)
    assert doc["status"] == "ok" and doc["truncated"] and doc["next_cursor"], doc
    before = sum(len(s.engine.calls) for s in router.slots.values())
    second = call(
        web, name, **args, format=["json", "markdown"], cursor=doc["next_cursor"], fresh=True
    )
    assert "structuredContent" not in second
    md, data = second["content"]
    assert md["text"].startswith("---")
    more = json.loads(data["text"])
    validate(more, schema)
    assert more["from_cache"] and more["markdown"] and not more["truncated"]
    single = call(web, name, **args, format="markdown")
    assert len(single["content"]) == 1 and single["content"][0]["text"].startswith("---")
    assert sum(len(s.engine.calls) for s in router.slots.values()) == before
    call(web, name, **args, format="json", fresh=True)
    assert sum(len(s.engine.calls) for s in router.slots.values()) > before
    assert call(web, name, **args, format="json", cursor=doc["next_cursor"])["isError"]


def test_progress(web: TestClient) -> None:
    messages = rpc(
        web,
        "tools/call",
        name="crawl",
        arguments=dict(urls=[URL, URL + "2"], format="json"),
        meta={"progressToken": "test"},
    )
    assert [m["params"]["progress"] for m in messages[:-1]] == [1, 2]
    assert len(json.loads(messages[-1]["result"]["content"][0]["text"])["results"]) == 2


CAPS = {"extensions": {TASKS: {}}, "elicitation": {"form": {}}}


def poll(web: TestClient, key: str) -> dict:
    for _ in range(100):
        job = rpc(web, "tasks/get", caps=CAPS, taskId=key)[-1]["result"]
        if job["status"] != "working":
            return job
        time.sleep(0.02)
    raise AssertionError("task still working")


def test_tasks(web: TestClient, router: Core) -> None:
    created = rpc(
        web,
        "tools/call",
        name="crawl_site",
        caps=CAPS,
        arguments=dict(url=URL, max_pages=3, format="json"),
    )[-1]["result"]
    assert created["resultType"] == "task"
    key = created["taskId"]
    assert "error" in rpc(web, "tasks/get", caps=CAPS, client="other", taskId=key)[-1]
    assert "error" in rpc(web, "tasks/get", taskId=key)[-1]
    job = poll(web, key)
    assert job["status"] == "completed" and "2 of 3" in job["statusMessage"]
    assert router.fetchers[0].calls == [URL, "https://shop.test/next"]


def test_elicit(web: TestClient, router: Core) -> None:
    router.slots["http"].cost = "paid"
    ledger = Ledger(router.paths.data / "spend.sqlite")
    router.guard = BudgetGuard(Budget(0, 2), ledger)
    args = dict(urls=[URL], format="json")
    first = rpc(web, "tools/call", caps=CAPS, name="crawl", arguments=args)[-1]["result"]
    assert first["resultType"] == "input_required" and not router.fetchers[0].calls
    key = next(iter(first["inputRequests"]))
    update: dict[str, Any] = dict(
        requestState=first["requestState"],
        inputResponses={key: {"action": "accept", "content": {"approve": True}}},
    )
    assert (
        "error"
        in rpc(
            web,
            "tools/call",
            caps=CAPS,
            name="crawl",
            arguments=dict(args, urls=[URL + "2"]),
            **update,
        )[-1]
    )
    assert not router.fetchers[0].calls
    answer = rpc(web, "tools/call", caps=CAPS, name="crawl", arguments=args, **update)[-1]
    assert "content" in answer["result"] and router.fetchers[0].calls == [URL]
    assert "error" in rpc(web, "tools/call", caps=CAPS, name="crawl", arguments=args, **update)[-1]
    ledger.close()


def test_auth(router: Core, monkeypatch: pytest.MonkeyPatch) -> None:
    key = AccessKey(verifier(b"synthetic"))
    monkeypatch.setenv("FW_MCP_ALLOWED_HOSTS", "proxy.test")
    with TestClient(
        make_app(router, False, bearer=key),
        base_url="http://proxy.test",
        headers=HEAD,
        client=("192.0.2.1", 12),
    ) as client:
        for path in ("/mcp", "/v0/fetch", "/health", "/v0/corpus/case"):
            assert client.post(path).status_code == 401
        client.headers["authorization"] = "Bearer wrong"
        assert client.post("/mcp").status_code == 401
        client.headers["authorization"] = "Bearer synthetic"
        assert "tools" in rpc(client, "tools/list")[-1]["result"]
        duplicate = [("authorization", "Bearer synthetic"), ("authorization", "Bearer wrong")]
        assert client.post("/mcp", headers=duplicate).status_code == 401
        assert client.post("/mcp", headers={"Host": "unlisted.test"}, json={}).status_code == 421
        assert client.get("/v0/secrets").status_code == 404
        assert client.post("/v0/corpus/case").status_code == 404
    with TestClient(
        make_app(router, False), base_url="http://localhost", client=("192.0.2.1", 12)
    ) as client:
        assert client.post("/mcp", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 401


def test_task_answers_and_cancellation(web: TestClient, router: Core) -> None:
    ledger = Ledger(router.paths.data / "spend.sqlite")
    router.slots["http"].cost = "paid"
    router.guard = BudgetGuard(Budget(0, 2), ledger)
    for cancel in (True, False):
        key = rpc(
            web,
            "tools/call",
            caps=CAPS,
            name="crawl_site",
            arguments=dict(url=URL, max_pages=1, format="json"),
        )[-1]["result"]["taskId"]
        waiting = poll(web, key)
        assert waiting["status"] == "input_required" and not router.fetchers[0].calls
        if cancel:
            rpc(web, "tasks/cancel", taskId=key, caps=CAPS)
            assert poll(web, key)["status"] == "cancelled"
        else:
            question = next(iter(waiting["inputRequests"]))
            answer = {question: {"action": "accept", "content": {"approve": True}}}
            assert (
                "error"
                in rpc(
                    web,
                    "tasks/update",
                    taskId=key,
                    caps=CAPS,
                    client="other",
                    inputResponses=answer,
                )[-1]
            )
            rpc(web, "tasks/update", taskId=key, caps=CAPS, inputResponses=answer)
            assert poll(web, key)["status"] == "completed"
            assert router.fetchers[0].calls == [URL]
    ledger.close()


def test_private_status_and_scope(web: TestClient, router: Core) -> None:
    from frankenweb.sessions import OpSessionStore, refs_from

    marker = "synthetic-value-12345"

    class Reader(TokenHolder):
        def read(self, ref: str) -> bytes:
            return json.dumps(
                {"cookies": [{"name": "id", "domain": "shop.test", "value": marker}]}
            ).encode()

    reader = Reader()
    reader.set(b"fake")
    router.sessions = OpSessionStore(
        refs_from({"test": ("op://test/item/state", ("shop.test",))}), reader
    )
    assert call(web, "crawl", urls=[URL], format="json", storage_state="/tmp/x")["isError"]
    args = dict(storage_state="test", max_pages=1, format="json", max_chars=20, url=URL)
    key = rpc(web, "tools/call", caps=CAPS, name="crawl_site", arguments=args)[-1]["result"][
        "taskId"
    ]
    page = poll(web, key)
    assert router.fetchers[0].opts[0].cookies
    assert marker not in str(page) and marker not in str(call(web, "site_sessions"))
    token = json.loads(page["result"]["content"][0]["text"])["next_cursor"]
    assert call(web, "crawl", urls=[URL], format="json", cursor=token)["isError"]
    reader.set(None)
    assert "error" in rpc(web, "tasks/get", caps=CAPS, taskId=key)[-1]
    assert call(web, "crawl_site", cursor=token, **args)["isError"]
    assert router.fetchers[0].calls == [URL]


@pytest.mark.parametrize(
    ("cookie_reply", "expected_status", "expected_state"),
    [
        (
            b'{"cookies":[{"name":"at-acbuk","domain":".amazon.co.uk","value":"test"}]}',
            "loaded",
            "logged_in",
        ),
        (
            b'{"cookies":[{"name":"at-acbuk","domain":".amazon.co.uk","value":"test","expires":1}]}',
            "expired",
            "expired",
        ),
        (None, "failed", None),
    ],
)
def test_site_sessions_reports_discovered_items(
    web: TestClient,
    router: Core,
    monkeypatch,
    cookie_reply: bytes | None,
    expected_status: str,
    expected_state: str | None,
) -> None:
    from frankenweb.sessions import OpSessionStore

    reader = TokenHolder()
    reader.set(b"test token")
    calls = []

    def stub_op(args: list[str], **_: object) -> bytes:
        calls.append(args)
        if args[0] == "read":
            if cookie_reply is None:
                raise OpError("read failed")
            return cookie_reply
        return (
            b'[{"title":"Amazon session","id":"amazonitem","vault":{"id":"vaultid"}},'
            b'{"title":"eBay session","id":"ebayitem","vault":{"id":"vaultid"}}]'
        )

    monkeypatch.setattr(reader, "run_op", stub_op)
    monkeypatch.setattr(
        reader,
        "list_items",
        lambda vault: json.loads(stub_op(["item", "list", "--vault", vault, "--format", "json"])),
    )
    monkeypatch.setattr(reader, "run_op", stub_op)
    now = [0.0]
    router.sessions = OpSessionStore({}, reader, clock=lambda: now[0], discover=True)
    initial = call(web, "site_sessions")
    assert not initial["isError"] and calls == []
    inventory = call(web, "site_sessions", refresh=True)
    assert not inventory["isError"] and len(calls) == 1
    now[0] += 60
    first = call(web, "site_sessions", refresh=True, site="amazon")
    second = call(web, "site_sessions", refresh=True)
    assert not first["isError"] and not second["isError"]
    result = json.loads(first["content"][0]["text"])
    assert result["refresh"] == {"status": "refreshed"}
    retry = json.loads(second["content"][0]["text"])["refresh"]
    assert retry["status"] == "rate_limited" and 0 < retry["retry_after_s"] <= 60
    sessions = result["sessions"]
    amazon = next(item for item in sessions if item["site"] == "amazon")
    assert amazon.get("state") == expected_state
    if expected_status == "expired":
        assert amazon["message"] == "Login expired: run /web:login amazon"
    status = {item["site"]: item["status"] for item in sessions}
    assert status == {
        "aliexpress": "not saved",
        "amazon": expected_status,
        "ebay": "saved",
        "makerworld": "not saved",
        "printables": "not saved",
        "reddit": "not saved",
    }
    assert not call(web, "site_sessions")["isError"]
    assert calls == [
        ["item", "list", "--vault", "web-sessions", "--format", "json"],
        ["item", "list", "--vault", "vaultid", "--format", "json"],
        ["read", "--no-newline", "op://vaultid/amazonitem/storage_state"],
    ]


def test_explicit_site_sessions_refresh_verifies_one_site(
    web: TestClient, router: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frankenweb.sessions import OpSessionStore, refs_from

    holder = TokenHolder()
    holder.set(b"test token")
    ref = "op://example/amazon/state"
    refs = refs_from({}, f"amazon={ref},ebay=op://example/ebay/state")
    calls = []

    def stub_op(args: list[str], **_: object) -> bytes:
        calls.append(args)
        return b'{"cookies":[{"name":"at-acbuk","domain":".amazon.co.uk","value":"test"}]}'

    monkeypatch.setattr(holder, "run_op", stub_op)
    store = router.sessions = OpSessionStore(refs, holder, clock=lambda: 0.0)

    async def expire() -> None:
        for _ in range(2):
            session = await store.get("amazon")
            assert session and session.state == "logged_in"
            store.reject(session)
        assert store.expired_warning("amazon")

    asyncio.run(expire())
    first = call(web, "site_sessions", refresh=True, site="amazon")
    second = call(web, "site_sessions", refresh=True, site="amazon")
    result = json.loads(first["content"][0]["text"])
    assert result["refresh"] == {"status": "refreshed"}
    assert {item["site"]: item["status"] for item in result["sessions"]} == {
        "amazon": "loaded",
        "ebay": "saved",
    }
    assert json.loads(second["content"][0]["text"])["refresh"] == {
        "status": "rate_limited",
        "retry_after_s": 60,
    }
    assert calls == [["read", "--no-newline", ref]] * 3


def test_search_content_stats_and_no_model_approval(web: TestClient, router: Core) -> None:
    result = call(web, "search", format="json", query="needle", include_content=True)
    assert len(json.loads(result["content"][0]["text"])["results"]) == 2
    assert router.fetchers[0].calls == [URL]
    for name in ("aliexpress_fetch_log", "firecrawl_local_log", "site_sessions"):
        assert not call(web, name)["isError"]
    assert call(web, "crawl", urls=[URL], format="json", approve=True)["isError"]
    assert call(web, "crawl", urls=[URL], format="json", output_format="json")["isError"]
    assert call(web, "crawl", urls=[URL], format="json", max_chars=True)["isError"]
    assert call(web, "needle")["isError"]
    assert router.recorder
    router.recorder.close()
    rows = stats.recent(router.paths.stats_db)
    assert len(rows) == 8 and len([row for row in rows if row["status"] == "bad_request"]) == 4
    assert "needle" not in str(rows) and URL not in str(rows)


def test_fetch_logs_before_the_schema_exists(paths: Paths) -> None:
    # The recorder creates stats.sqlite on its own thread: the file can exist, WAL
    # on, before the calls table does. A log read in that window is an empty log.
    core = Core(paths, "test", TokenHolder(), None)
    db = paths.stats_db
    db.parent.mkdir(parents=True)
    names = ("aliexpress_fetch_log", "firecrawl_local_log")
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        assert db.is_file()
        assert [history(core, name, 90) for name in names] == [{}, {}]
    finally:
        writer.close()
    conn = stats.connect(db)
    try:
        tried = [{"step": "fetch", "engine": "firecrawl-local", "outcome": "ok", "wall_s": 0.1}]
        stats.insert(conn, stats.Call("crawl", domain="aliexpress.com", status="ok"))
        stats.insert(conn, stats.Call("crawl", engines_tried=tried, status="error"))
    finally:
        conn.close()
    assert [history(core, name, 90) for name in names] == [{"ok": 1}, {"error": 1}]


def test_fields_sections_and_free_only(web: TestClient, router: Core) -> None:
    router.slots["index"].cost = "paid"
    error = call(web, "search", query="test", format="json")
    assert json.loads(error["content"][0]["text"])["status"] == "error"
    assert not router.slots["index"].engine.calls
    page = call(
        web,
        "crawl",
        urls=[URL],
        format="json",
        fields=["body"],
        sections=["Product"],
        remove_links=True,
    )
    body = json.loads(page["content"][0]["text"])
    assert "select this" in body["markdown"] and "](https" not in body["markdown"]
    assert "engine" not in body and "blocks" not in body


def test_search_from_generation(
    paths: Paths, make_gen: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[1]
    for name in ("engines.toml", "chains.toml"):
        (paths.defaults / name).write_bytes((root / name).read_bytes())
    cfg = config.load(paths)
    resolved = {}
    for key in ("searxng", "scrapling-http", "trafilatura", "html-to-markdown"):
        spec = cfg.spec(key)
        assert spec.enabled
        resolved[key] = dict(
            run_mode=spec.run_mode,
            cost=spec.get("cost"),
            entry=spec.get("entry"),
            base_url=spec.get("base_url"),
            resolved=spec.get("version", "remote"),
        )
    make_gen("test", dict(engines=resolved))
    seen = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None: ...
        def reply(self, ctype: str, data: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            seen.append((self.path, form, self.headers.get("authorization")))
            if len(seen) == 1:
                self.send_error(503)
                return
            if form["q"] in (["empty"], ["failed"]):
                failures = (
                    [["qwant", "CAPTCHA"], ["bing", "timeout"]] if form["q"] == ["failed"] else []
                )
                self.reply(
                    "application/json",
                    json.dumps(dict(results=[], unresponsive_engines=failures)).encode(),
                )
                return
            self.reply(
                "application/json",
                json.dumps(
                    dict(
                        unresponsive_engines=[["qwant", "CAPTCHA"]],
                        results=[
                            dict(url=base + "/item", title="Loopback result", content="Excerpt")
                        ],
                    )
                ).encode(),
            )

        def do_GET(self) -> None:
            seen.append((self.path, {}, self.headers.get("authorization")))
            data = (
                b"<html><body><article><p>"
                + b"Rendered by the HTTP engine. " * 42
                + b"</p></article></body></html>"
            )
            self.reply("text/html", data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("SEARXNG_URL", base)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        core = Core.load(paths, "test", TokenHolder(), None)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            app = make_app(core, False, bearer=AccessKey(verifier(b"synthetic")))
            with TestClient(
                app,
                base_url="http://localhost",
                headers={**HEAD, "authorization": "Bearer synthetic"},
            ) as client:
                args = dict(
                    query="topic words",
                    format="json",
                    engines=["one", "two"],
                    pageno=2,
                    max_retries=2,
                    include_content=True,
                )
                first = call(client, "search", query="check attempts", max_retries=1, format="json")
                assert json.loads(first["content"][0]["text"])["status"] == "error"
                assert len(seen) == 1
                seen.clear()
                answer = call(client, "search", **args)
                pages = json.loads(answer["content"][0]["text"])["results"]
                assert "Loopback result" in pages[0]["markdown"]
                assert "Rendered by the HTTP engine" in pages[1]["markdown"], (seen, pages[1])
                assert "Rendered by" in str(call(client, "search", **args))
                assert len(seen) == 3
                assert seen[0] == seen[1] and seen[0][0] == "/search"
                assert seen[0][1]["engines"] == ["one,two"]
                assert seen[0][1]["q"] == ["topic words"] and seen[0][1]["pageno"] == ["2"]
                assert seen[2][0] == "/item" and not any(row[-1] for row in seen)
                assert pages[0]["status"] == "ok" and not pages[0]["warnings"]
                empty = call(client, "search", query="empty", format="json")
                page = json.loads(empty["content"][0]["text"])
                assert page["status"] == "ok" and page["markdown"] == "No results"
                failed = call(client, "search", query="failed", format="json")
                page = json.loads(failed["content"][0]["text"])
                assert page["status"] == "error" and not page["markdown"]
                assert page["warnings"] == ["SearXNG reported failed search engines: qwant, bing"]
        finally:
            server.shutdown()
            thread.join()
            if core.cache:
                core.cache.close()


def test_exact_keeps_short_repeats(web: TestClient, router: Core) -> None:
    short, long = "a" * 39, "b" * 40
    raw = "\n\n".join([short, long, short, long])
    router.fetchers[0].reply = EngineReply("ok", 200, URL, "text/markdown", markdown=raw)
    for mode, copies in (("exact", 1), ("off", 2)):
        result = call(web, "crawl", urls=[URL], format="json", dedup_mode=mode)
        body = json.loads(result["content"][0]["text"])["markdown"]
        assert body.count(short) == 2
        assert body.count(long) == copies


def test_off_ignores_already_deduplicated_cache(web: TestClient, router: Core) -> None:
    paragraph = "This repeated paragraph was lost from older cached pages."
    raw = f"{paragraph}\n\n{paragraph}"
    router.fetchers[0].reply = EngineReply("ok", 200, URL, "text/markdown", markdown=raw)
    # Seed the pre-upgrade key through the chain that still deduplicates on write.
    opts = chains.RequestOpts(ocr=True, keep_duplicates=False)
    old, _ = asyncio.run(router.fetch_envelope(URL, opts=opts))
    assert old.markdown.count(paragraph) == 1
    assert router.cache and router.cache.get(cache.make_key(URL, ocr=True))

    result = call(web, "crawl", urls=[URL], format="json", dedup_mode="off")
    page = json.loads(result["content"][0]["text"])
    assert page["from_cache"] is False
    assert page["markdown"].count(paragraph) == 2
    assert router.fetchers[0].calls == [URL, URL]


def test_search_content_caches_both_copies_for_off(web: TestClient, router: Core) -> None:
    paragraph = "This repeated paragraph appears once in the search preview."
    raw = f"{paragraph}\n\n{paragraph}"
    router.fetchers[0].reply = EngineReply("ok", 200, URL, "text/markdown", markdown=raw)
    result = call(web, "search", format="json", query="needle", include_content=True)
    preview = json.loads(result["content"][0]["text"])["results"][1]
    assert preview["markdown"].count(paragraph) == 1
    assert router.fetchers[0].calls == [URL]

    result = call(web, "crawl", urls=[URL], format="json", dedup_mode="off")
    page = json.loads(result["content"][0]["text"])
    assert page["from_cache"] is True
    assert page["markdown"].count(paragraph) == 2
    assert router.fetchers[0].calls == [URL]


@pytest.mark.parametrize("name", ["crawl", "crawl_site"])
@pytest.mark.parametrize("first", ["exact", "off"])
def test_dedup_views(web: TestClient, router: Core, name: str, first: str) -> None:
    paragraph = "This paragraph repeats verbatim in several parts of a single document."
    code = f"~~~\n{paragraph}\n~~~"
    raw = f"# Start\n\n{paragraph}\n\n{code}\n\n{paragraph}\n\n{code}\n\n[end](/finish)"
    router.fetchers[0].reply = EngineReply("ok", 200, URL, "text/markdown", markdown=raw)

    def read(mode: str | None, **kwargs: Any) -> dict:
        args = {**TOOLS[name], **kwargs}
        if mode:
            args["dedup_mode"] = mode
        answer = call(web, name, **args, format=["markdown", "json"])
        md, doc = answer["content"]
        body = json.loads(doc["text"])
        assert body["markdown"] in md["text"]
        return body

    one = read(first)
    assert one["from_cache"] is False
    exact = read(None)
    off = read("off")
    assert read("unknown")["markdown"] == exact["markdown"]
    assert one["markdown"] == (exact if first == "exact" else off)["markdown"]
    assert exact["from_cache"] and off["from_cache"]
    assert exact["markdown"].count(paragraph) == 3
    assert off["markdown"].count(paragraph) == 4
    for mode, body in (("exact", exact), ("off", off)):
        assert body["markdown"].count(code) == 2
        assert "https://shop.test/finish" in body["markdown"]
        page = read(mode, max_chars=50)
        token = page["next_cursor"]
        assert token and page["chars_total"] == len(body["markdown"])
        assert page["markdown"] + read(mode, cursor=token)["markdown"] == body["markdown"]
        other = "off" if mode == "exact" else "exact"
        assert call(web, name, **TOOLS[name], cursor=token, format="json", dedup_mode=other)[
            "isError"
        ]
    assert router.fetchers[0].calls == [URL]
    read("exact", fresh=True)
    assert read("off")["markdown"] == off["markdown"]
    assert router.fetchers[0].calls == [URL, URL]


def test_crawl_compatibility(web: TestClient, router: Core) -> None:
    tools = {
        t["name"]: t["inputSchema"]["properties"]
        for t in rpc(web, "tools/list")[-1]["result"]["tools"]
    }
    for name in ("crawl", "crawl_site"):
        assert tools[name]["dedup_mode"]["default"] == "exact"
        assert "maximum" not in tools[name]["timeout"]
        assert call(web, name, **TOOLS[name], format="json", timeout=0)["isError"]
        assert call(web, name, **TOOLS[name], format="json", timeout=False)["isError"]
    assert "maximum" not in tools["crawl_site"]["max_pages"]
    assert call(web, "crawl", urls=[URL], format="json", wait_ms=-1)["isError"]
    assert call(web, "crawl", urls=[URL], format="json", wait_ms=30001)["isError"]
    for tool in ("aliexpress_fetch_log", "firecrawl_local_log"):
        assert call(web, tool, days=0)["isError"]
        assert not call(web, tool, days=90).get("isError")
        assert call(web, tool, days=91)["isError"]
    for mode in ("exact", "off"):
        result = call(web, "crawl", urls=[URL, URL], timeout=300, format="json", dedup_mode=mode)
        pages = json.loads(result["content"][0]["text"])["results"]
        assert [p["url"] for p in pages] == [URL, URL]
    assert router.fetchers[0].calls == [URL]
    assert router.fetchers[0].opts[0].timeout_s == 300
    site = call(web, "crawl_site", url=URL, timeout=900, max_pages=200, format="json")
    assert len(json.loads(site["content"][0]["text"])["results"]) == 2
    assert router.fetchers[0].opts[-1].timeout_s == 900
    for n in (5000, 25000):
        result = call(web, "reddit_thread", post="abcd1", comment_limit=n, format="json")
        assert json.loads(result["content"][0]["text"])["status"] == "ok"
        assert any(f"limit={n}" in url for url in router.fetchers[0].calls)
    capped = call(web, "reddit_thread", post="abcd1", comment_limit=25001, format="json")
    assert json.loads(capped["content"][0]["text"])["from_cache"]
    assert not any("25001" in url for url in router.fetchers[0].calls)


@pytest.mark.parametrize(
    ("tool", "inputs", "expected"),
    [
        (
            "crawl",
            dict(wait_for="", wait_ms=30000, concurrency=17),
            dict(wait_for=None, concurrency=16),
        ),
        ("crawl", dict(concurrency=0), dict(concurrency=1)),
        ("crawl_site", dict(max_depth=11), dict(max_depth=10)),
        (
            "reddit_posts",
            dict(sort="other", time="unknown", limit=110),
            dict(sort="hot", time="week", limit=100),
        ),
        ("reddit_posts", dict(limit=0), dict(limit=1)),
        (
            "reddit_thread",
            dict(comment_limit=0, max_depth=51, max_comment_chars=20001),
            dict(comment_limit=1, max_depth=50, max_comment_chars=20000),
        ),
        (
            "search",
            dict(pageno=0, max_retries=0, max_results=0, time_range="bad"),
            dict(pageno=1, max_retries=1, max_results=1, time_range=None),
        ),
        (
            "search",
            dict(
                max_retries=11,
                max_results=100,
                providers=[" SearXNG ", "searxng"],
                time_range="DAY",
            ),
            dict(max_retries=10, max_results=50, providers=["searxng"], time_range="day"),
        ),
    ],
)
def test_runtime_limits(tool: str, inputs: dict, expected: dict) -> None:
    from frankenweb.mcp.catalog import arguments

    result = arguments(tool, {**TOOLS[tool], "format": "json", **inputs})
    assert {key: result[key] for key in expected} == expected


def test_runtime_rejections(web: TestClient, router: Core) -> None:
    for tool, overrides in (
        ("crawl", dict(urls=[])),
        ("crawl", dict(urls=[URL] * 101)),
        ("crawl", dict(urls=[URL + "s" * 4096])),
        ("crawl", dict(storage_state="")),
        ("crawl", dict(wait_ms=1.0)),
        ("crawl_site", dict(max_pages=0)),
        ("search", dict(categories=["test"] * 101)),
        ("search", dict(safesearch=3)),
        ("search", dict(pageno=101)),
        ("search", dict(providers=[])),
        ("search", dict(providers=["other"])),
        ("search", dict(providers=["youcom", "searxng"])),
        ("reddit_posts", dict(author="s" * 4097)),
    ):
        assert call(web, tool, format="json", **(TOOLS[tool] | overrides))["isError"]
    assert not router.fetchers[0].calls and not router.slots["index"].engine.calls


def test_sdk_context_strips_authorization(web: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from frankenweb.mcp import jobs

    inspect = jobs.identity
    seen = []

    def capture(ctx: jobs.Context) -> tuple[str, str]:
        request = ctx.request
        assert request is not None
        # Observe the actual SDK request for both tool calls and task polls.
        seen.append((ctx.method, "authorization" in request.headers))
        return inspect(ctx)

    monkeypatch.setattr(jobs, "identity", capture)
    new = rpc(
        web,
        "tools/call",
        caps=CAPS,
        name="crawl_site",
        arguments={"url": URL, "format": "json", "max_pages": 1},
    )[-1]["result"]
    assert poll(web, new["taskId"])["status"] == "completed"
    assert {method for method, _ in seen} == {"tools/call", "tasks/get"}
    assert not any(present for _, present in seen)


def test_abandoned_approval_releases_slot(router: Core, monkeypatch: pytest.MonkeyPatch) -> None:
    from frankenweb.mcp import server

    jobs = server.Jobs(router)
    monkeypatch.setattr(server, "Jobs", lambda _: jobs)
    ledger = Ledger(router.paths.data / "spend.sqlite")
    router.slots["http"].cost = "paid"
    router.guard = BudgetGuard(Budget(0, 2), ledger, ask_timeout_s=0.2)
    try:
        with TestClient(
            make_app(router, False, bearer=AccessKey(verifier(b"synthetic"))),
            base_url="http://localhost",
            headers={**HEAD, "authorization": "Bearer synthetic"},
        ) as client:
            pending = rpc(
                client,
                "tools/call",
                caps=CAPS,
                name="crawl",
                arguments=dict(urls=[URL], format="json"),
            )[-1]["result"]
            assert pending["resultType"] == "input_required"
            deadline = time.monotonic() + 3
            while jobs.jobs and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not jobs.jobs and not router.fetchers[0].calls
    finally:
        ledger.close()


def test_site_timeout_reports_reason(
    web: TestClient, router: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    async def slow(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(router, "fetch_envelope", slow)
    result = call(web, "crawl_site", url=URL, timeout=1, format="json")
    assert result["isError"] and "Site crawl timed out" in result["content"][0]["text"]


def test_plate_ideas_tool(web: TestClient, router: Core) -> None:
    result = call(web, "plate_ideas", seeds=["LEX", "MAX"], first_registered="2020-10", limit=5)
    found = json.loads(result["content"][0]["text"])["candidates"]
    assert not result.get("isError") and len(found) == 5
    assert {"plate", "format", "tier", "age_fit", "age_identifiers", "search_term"} <= set(found[0])
    assert all(c["age_fit"] for c in found)
    assert not router.fetchers[0].calls
    for bad in (
        dict(seeds=["LEX"], first_registered="soon"),
        dict(seeds=["TOOLONGX"], first_registered="2020-10"),
        dict(seeds=[], first_registered="2020-10"),
        dict(seeds=["LEX"], first_registered="2020-10", initials="ABCD"),
        dict(seeds=["LEX"]),
    ):
        assert call(web, "plate_ideas", **bad)["isError"]
