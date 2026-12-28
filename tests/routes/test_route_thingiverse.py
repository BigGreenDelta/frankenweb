"""The Thingiverse route: thing ids, the Markdown and blocks, and the captured API answers.

THING and FILES are the shapes of the page's own /api/v2/things/<id>/complete and
/api/things/<id>/files answers, with made-up values (ported from the fork's route
tests, commit 7ec3d32).
"""

import asyncio
import json
import logging
import tomllib
from dataclasses import replace
from importlib.metadata import version
from types import SimpleNamespace
from typing import Any

import pytest
from routefakes import CORPUS, HERE, context
from test_core import _core
from test_recovery import ReplayPage

from frankenweb import chains
from frankenweb.cache import Cache
from frankenweb.corpus.score import failures
from frankenweb.engines import _browser
from frankenweb.engines.base import Captured, EngineContext, EngineReply, ReplyStatus
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.envelope.types import Links, Table
from frankenweb.extraction import Intent
from frankenweb.pacing import Pacer
from frankenweb.paths import Paths, resolve
from frankenweb.routes import load
from frankenweb.routes import thingiverse as tv
from frankenweb.secrets import OpError, TokenHolder


@pytest.fixture(autouse=True)
def _no_challenge_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tv, "CHALLENGE_RETRY_S", 0.0)


THING = {
    "id": 42,
    "name": "Test Holder",
    "public_url": "https://www.thingiverse.com/thing:42",
    "created_at": "2015-09-09T00:55:09+00:00",
    "creator": {"name": "maker1", "public_url": "https://www.thingiverse.com/maker1"},
    "license": "Creative Commons - Attribution",
    "like_count": 58468,
    "collect_count": 12,
    "make_count": 441,
    "remix_count": 37,
    "comment_count": 229,
    "file_count": 2,
    "download_count": 1200,
    "is_featured": True,
    "tags": [{"name": "battery"}, {"name": "stackable"}],
    "ancestors": [
        {"id": 7, "name": "Original", "public_url": "https://www.thingiverse.com/thing:7"}
    ],
    "description_html": "<p>fallback description</p>",
    "details_parts": [
        {
            "type": "summary",
            "name": "Summary",
            "data": [
                {"content": '<div><h2>About</h2><p>See <a href="/thing:9">this</a>.</p></div>'}
            ],
        },
        {
            "type": "settings",
            "name": "Print Settings",
            "data": [
                {
                    "printer": "<div><p>Hephestos 2</p></div>",
                    "supports": "No",
                    "infill": "<div><p>15%</p></div>",
                    "notes": "",
                }
            ],
        },
        {"type": "tips", "name": "Post-Printing"},
        {
            "type": "design",
            "name": "How I Designed This",
            "data": [{"content": "<p>Fusion 360.</p>"}],
        },
    ],
    "zip_data": {"files": [{"name": "zip-only.stl"}]},
}
FILES = [
    {"name": "AA-Base.stl", "size": 92584, "public_url": "https://www.thingiverse.com/download:1"},
    {"name": "big.stl", "size": 22_990_000, "public_url": "https://www.thingiverse.com/download:2"},
]
URL = "https://www.thingiverse.com/thing:42"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.thingiverse.com/thing:1004996", "1004996"),
        ("https://thingiverse.com/thing:1004996/", "1004996"),
        ("https://www.thingiverse.com/thing:1004996/files", "1004996"),
        ("http://WWW.Thingiverse.com/thing:5/comments?x=1", "5"),
        ("https://www.thingiverse.com/adoniram", None),
        ("https://www.thingiverse.com/thing:abc", None),
        ("https://www.thingiverse.com/thing:5/files/extra", None),
        ("https://evil-thingiverse.com/thing:5", None),
        ("https://www.printables.com/model/12345", None),
    ],
)
def test_thing_id(url, expected):
    assert tv.thing_id(url) == expected


def test_target_is_the_canonical_thing_page():
    route = tv.ThingiverseRoute()
    assert (
        route.target("https://thingiverse.com/thing:5/files")
        == "https://www.thingiverse.com/thing:5"
    )
    assert route.target("https://example.com/") is None


def test_markdown_has_the_page_facts():
    md = tv.thing_markdown(THING, FILES, URL)
    assert md.startswith("# Test Holder\n")
    assert "- **Designer:** [maker1](https://www.thingiverse.com/maker1)" in md
    assert "- **Published:** 2015-09-09" in md
    assert "- **Licence:** Creative Commons - Attribution" in md
    assert "Likes 58,468" in md and "Makes 441" in md and "Downloads 1,200" in md
    assert "- **Marked:** featured" in md
    assert "- **Tags:** battery, stackable" in md
    assert "- **Remix of:** [Original](https://www.thingiverse.com/thing:7)" in md
    # The summary part wins over description_html; site links get the host.
    assert "## About" in md and "fallback description" not in md
    assert "[this](https://www.thingiverse.com/thing:9)" in md
    # Print settings: one line each, empty values left out, no empty sections.
    assert "- **Printer:** Hephestos 2\n- **Supports:** No\n- **Infill:** 15%" in md
    assert "Notes" not in md and "Post-Printing" not in md
    assert "## How I Designed This\n\nFusion 360." in md
    assert "## Files (2)" in md
    assert "- [AA-Base.stl](https://www.thingiverse.com/download:1) (90.4 KB)" in md
    assert "(21.9 MB)" in md and "zip-only.stl" not in md


def test_without_a_file_list_the_zip_names_stand_in():
    thing = {**THING, "details_parts": []}
    md = tv.thing_markdown(thing, None, URL)
    assert "## Files (1)\n\n- zip-only.stl" in md
    assert "fallback description" in md


def test_blocks():
    links, stats, settings = tv.thing_blocks(THING, FILES)
    assert isinstance(links, Links)
    assert [(i.text, i.href) for i in links.items] == [
        ("AA-Base.stl", "https://www.thingiverse.com/download:1"),
        ("big.stl", "https://www.thingiverse.com/download:2"),
    ]
    assert isinstance(stats, Table) and stats.caption == "Stats"
    assert ["Likes", "58468"] in stats.rows and ["Downloads", "1200"] in stats.rows
    assert isinstance(settings, Table) and settings.caption == "Print Settings"
    assert settings.rows == [["Printer", "Hephestos 2"], ["Supports", "No"], ["Infill", "15%"]]
    # zip names have no link: no Links block
    assert not [
        b for b in tv.thing_blocks({**THING, "details_parts": []}, None) if isinstance(b, Links)
    ]


def _api(path: str, body: object, status: int = 200) -> Captured:
    return Captured(
        f"https://www.thingiverse.com{path}", status, "application/json", json.dumps(body).encode()
    )


URL5141773 = "https://www.thingiverse.com/thing:5141773"


def browser(*captured: Captured, status: ReplyStatus = "ok", http: int = 200) -> FakeBrowser:
    return FakeBrowser(
        "stealth",
        reply=EngineReply(
            status, http, URL, "text/html", html="<html></html>", captured=list(captured)
        ),
    )


def run(br: FakeBrowser, url: str = URL):
    ctx = context(url, browser=br, browser_id=br.id)
    return asyncio.run(tv.ThingiverseRoute().run(ctx))


def test_official_api_reads_one_token_for_concurrent_requests(monkeypatch):
    # Exercise the success path independently of the recorded access block.
    detail_url = "https://api.thingiverse.com/things/42"
    files_url = f"{detail_url}/files"
    payloads = {
        detail_url: {
            "id": 42,
            "name": "Example bracket",
            "creator": {
                "name": "example-maker",
                "public_url": "https://www.thingiverse.com/example-maker",
            },
            "license": "Creative Commons - Attribution",
            "like_count": 12,
            "collect_count": 7,
            "download_count": 19,
            "added": "2026-01-10T01:02:03Z",
        },
        files_url: [
            {"id": 101, "name": "bracket.stl", "size": 1024},
            {
                "id": 102,
                "name": "bracket-cap.stl",
                "size": 4096,
                "public_url": "https://www.thingiverse.com/download:102",
            },
        ],
    }

    def reply(url: str) -> EngineReply:
        return EngineReply(
            "ok", 200, url, "application/json", raw=json.dumps(payloads[url]).encode()
        )

    reads = []
    canary = "fake-app-token"
    holder = TokenHolder()
    holder.set(b"fake-1password-token")

    def read(ref: str) -> bytes:
        reads.append(ref)
        return canary.encode()

    monkeypatch.setattr(holder, "read", read)
    route = load(holder)[tv.NAME]
    fetcher = FakeFetcher("http", reply=reply)

    async def exercise():
        return await asyncio.gather(
            *(route.run(context(URL, fetcher=fetcher, fetcher_id=fetcher.id)) for _ in range(2))
        )

    assert reads == []
    for result in asyncio.run(exercise()):
        assert result.status == "ok" and result.title == "Example bracket"
        assert "[example-maker](https://www.thingiverse.com/example-maker)" in result.markdown
        assert "Creative Commons - Attribution" in result.markdown
        assert "Likes 12, Collects 7, Files 2, Downloads 19" in result.markdown
        assert "## Files (2)" in result.markdown
        assert "[bracket.stl](https://www.thingiverse.com/download:101) (1.0 KB)" in result.markdown
        assert len(result.evidence["files"][0].value) == 2
        assert canary not in repr(result)
    assert reads == ["op://web-sessions/Thingiverse API/credential"]
    assert fetcher.calls.count(detail_url) == fetcher.calls.count(files_url) == 2
    assert all(opt.bearer_token == canary and not opt.follow_redirects for opt in fetcher.opts)
    assert {opt.user_agent for opt in fetcher.opts} == {
        f"frankenweb/{version('frankenweb')} (+https://github.com/BigGreenDelta/frankenweb)"
    }


@pytest.mark.parametrize("status", [None, 401, 403])
def test_official_api_blocks_without_access(monkeypatch, status):
    canary = "fake-app-token"
    holder = TokenHolder()
    holder.set(b"fake-1password-token")

    def read(ref: str) -> bytes:
        if status is None:
            raise OpError(canary)
        return canary.encode()

    monkeypatch.setattr(holder, "read", read)
    fetcher = FakeFetcher("http", reply=EngineReply("blocked", status, "", raw=canary.encode()))
    br = browser()
    result = asyncio.run(
        load(holder)[tv.NAME].run(
            context(URL, fetcher=fetcher, fetcher_id=fetcher.id, browser=br, browser_id=br.id)
        )
    )
    assert result.status == ("failed" if status == 403 else "final")
    assert result.no_cache and not result.block
    if status == 403:
        assert result.warnings == [result.reason]
    assert (
        result.reason
        == {
            None: "Thingiverse token read failed, retry in 300 s",
            401: tv.REJECTED_REASON,
            403: "Thingiverse API refused access (HTTP 403)",
        }[status]
    )
    assert canary not in repr(result)
    assert not br.calls
    assert fetcher.calls == (["https://api.thingiverse.com/things/42"] if status else [])


@pytest.mark.parametrize("failure", [OpError("read failed"), RuntimeError("unexpected failure")])
def test_app_token_retry_window_and_token_change(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    holder = TokenHolder()
    holder.set(b"fake-service-account")
    now = 0.0
    attempts = []
    answers = iter((failure, b"", b"app-token-one", b"app-token-two", b"app-token-three"))

    def read(ref: str) -> bytes:
        attempts.append(now)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(holder, "read", read)
    route = tv.ThingiverseRoute(holder, clock=lambda: now)
    fetcher = FakeFetcher("http", reply=EngineReply("blocked", 401, ""))
    ctx = context(URL, fetcher=fetcher, fetcher_id=fetcher.id)

    async def exercise() -> None:
        nonlocal now
        for instant, left in ((0, 300), (1, 299), (299, 1), (300, 300), (301, 299), (599, 1)):
            now = instant
            result = await route.run(ctx)
            assert result.reason == f"Thingiverse token read failed, retry in {left} s"
            assert not result.block
        assert attempts == [0, 300] and not fetcher.calls

        for instant, reason in (
            (600, tv.REJECTED_REASON),
            (601, f"{tv.REJECTED_REASON}, retry in 299 s"),
            (899, f"{tv.REJECTED_REASON}, retry in 1 s"),
        ):
            now = instant
            result = await route.run(ctx)
            assert result.reason == reason and not result.block
        assert attempts == [0, 300, 600]
        assert [opts.bearer_token for opts in fetcher.opts] == ["app-token-one"]

        now = 900
        await route.run(ctx)
        assert attempts == [0, 300, 600, 900]
        assert fetcher.opts[-1].bearer_token == "app-token-two"
        now = 901
        holder.set(b"replacement-service-account")
        await route.run(ctx)
        assert attempts == [0, 300, 600, 900, 901]
        assert fetcher.opts[-1].bearer_token == "app-token-three"

    asyncio.run(exercise())


def test_official_api_stops_at_recorded_challenge(monkeypatch: pytest.MonkeyPatch) -> None:
    record = json.loads((HERE / "thingiverse-api-challenge.json").read_text())
    holder = TokenHolder()
    holder.set(b"fake-1password-token")
    monkeypatch.setattr(holder, "read", lambda _, **__: b"fake-app-token")
    fetcher = FakeFetcher(
        "http",
        reply=EngineReply(
            "blocked",
            record["status"],
            record["url"],
            record["headers"]["content-type"],
            raw=record["body"].encode(),
            cloudflare_challenge=record["headers"]["cf-mitigated"] == "challenge",
        ),
    )
    br = browser()
    ctx = context(
        "https://www.thingiverse.com/thing:763622",
        fetcher=fetcher,
        fetcher_id=fetcher.id,
        browser=br,
        browser_id=br.id,
    )

    result = asyncio.run(load(holder)[tv.NAME].run(ctx))

    assert result.status == "final" and result.block and result.no_cache
    assert result.reason == (
        "Cloudflare challenge blocked access to the Thingiverse API (HTTP 403) after a retry; "
        "the token was not checked"
    )
    # One retry after the challenge, then an honest stop.
    assert fetcher.calls == [record["url"]] * 2
    assert not br.calls


def _challenge_reply() -> EngineReply:
    """The scrubbed Cloudflare challenge the live router got from the API on 2026-12-20."""
    record = json.loads((HERE / "thingiverse-api-challenge-live.json").read_text())
    return EngineReply(
        "blocked",
        record["status"],
        record["url"],
        record["headers"]["content-type"],
        raw=record["body"].encode(),
        cloudflare_challenge=record["headers"]["cf-mitigated"] == "challenge",
    )


def test_api_challenge_window_keeps_the_token_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 97: Cloudflare challenged every API request for about 20 minutes.

    The token loaded fine. Each call made one request that the Cloudflare edge
    answered with a challenge, so the reason must say challenge, not token.
    No floor may follow a challenge: once Cloudflare lets requests through, the
    same route answers with the token it already holds.
    """
    holder = TokenHolder()
    holder.set(b"fake-1password-token")
    reads: list[str] = []

    def read(ref: str) -> bytes:
        reads.append(ref)
        return b"fake-app-token"

    monkeypatch.setattr(holder, "read", read)
    detail = "https://api.thingiverse.com/things/5141773"
    challenged = True

    def reply(url: str) -> EngineReply:
        if challenged:
            return _challenge_reply()
        body: object = (
            {"id": 5141773, "name": "Example lock", "like_count": 3}
            if url == detail
            else [{"id": 1, "name": "lock.stl", "size": 10}]
        )
        return EngineReply("ok", 200, url, "application/json", raw=json.dumps(body).encode())

    fetcher = FakeFetcher("http", reply=reply)
    route = tv.ThingiverseRoute(holder, clock=lambda: 0.0)
    expected = (
        "Cloudflare challenge blocked access to the Thingiverse API (HTTP 403) after a retry; "
        "the token was not checked"
    )

    async def exercise() -> None:
        nonlocal challenged
        for url in ("https://www.thingiverse.com/download:11105949", URL5141773, URL5141773):
            result = await route.run(context(url, fetcher=fetcher, fetcher_id=fetcher.id))
            assert result.status == "final" and result.block and result.no_cache
            assert result.reason == expected
        # Two API requests per call (one retry), and the token was read once.
        file = "https://api.thingiverse.com/files/11105949"
        assert fetcher.calls == [file, file, detail, detail, detail, detail]
        assert reads == ["op://web-sessions/Thingiverse API/credential"]

        challenged = False
        result = await route.run(context(URL5141773, fetcher=fetcher, fetcher_id=fetcher.id))
        assert result.status == "ok" and result.title == "Example lock"
        assert len(reads) == 1

    asyncio.run(exercise())


def test_api_challenge_retry_recovers_once_cloudflare_lets_it_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 132: an intermittent challenge on the first request gets one retry."""
    holder = TokenHolder()
    holder.set(b"fake-1password-token")
    monkeypatch.setattr(holder, "read", lambda _, **__: b"fake-app-token")
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(tv, "CHALLENGE_RETRY_S", 3.0)
    monkeypatch.setattr(tv.asyncio, "sleep", pause)
    detail = "https://api.thingiverse.com/things/5141773"
    seen: list[str] = []

    def reply(url: str) -> EngineReply:
        seen.append(url)
        if len(seen) == 1:
            return _challenge_reply()
        body: object = (
            {"id": 5141773, "name": "Example lock", "like_count": 3}
            if url == detail
            else [{"id": 1, "name": "lock.stl", "size": 10}]
        )
        return EngineReply("ok", 200, url, "application/json", raw=json.dumps(body).encode())

    fetcher = FakeFetcher("http", reply=reply)
    route = tv.ThingiverseRoute(holder, clock=lambda: 0.0)
    result = asyncio.run(route.run(context(URL5141773, fetcher=fetcher, fetcher_id=fetcher.id)))

    assert result.status == "ok" and result.title == "Example lock"
    assert fetcher.calls == [detail, detail, f"{detail}/files"]
    assert pauses == [3.0]


def test_token_reasons_are_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    holder = TokenHolder()
    fetcher = FakeFetcher("http", reply=_challenge_reply())
    route = tv.ThingiverseRoute(holder, clock=lambda: 0.0)
    ctx = context(URL, fetcher=fetcher, fetcher_id=fetcher.id)

    missing = asyncio.run(route.run(ctx))
    assert missing.reason == tv.NO_SESSION_REASON and not missing.block
    assert not fetcher.calls

    holder.set(b"fake-1password-token")
    monkeypatch.setattr(holder, "read", lambda _, **__: b"")
    failed = asyncio.run(route.run(ctx))
    assert failed.reason == "Thingiverse token read failed, retry in 300 s"
    assert not failed.block and not fetcher.calls

    reasons = {missing.reason, failed.reason, tv.REJECTED_REASON, tv.CHANGED_REASON}
    assert len(reasons) == 4
    assert not any("Cloudflare" in reason for reason in reasons)


@pytest.mark.parametrize("capture_empty", [True, False], ids=["empty-capture", "missing-capture"])
@pytest.mark.parametrize(
    ("names_survive", "count"),
    [(True, 2), (True, 3), (False, 0), (False, 2)],
    ids=["mixed-matching", "mixed-mismatch", "all-rejected-zero", "all-rejected-mismatch"],
)
def test_zip_fallback_reports_unreadable_rows(
    capture_empty: bool, names_survive: bool, count: int
) -> None:
    complete_path = "/api/v2/things/42/complete"
    rows: list[object] = [
        {"name": "null\x00byte.stl"},
        {"name": "zero\u200bwidth.stl"},
        {"name": "lone\ud800surrogate.stl"},
        {"name": " \t\u00a0 "},
        {"name": "other.stl", "thing_id": 7},
        {"name": 17},
        None,
    ]
    if names_survive:
        rows += [
            {"name": "  hull\u00a0v2.stl ", "public_url": "https://www.thingiverse.com/download:9"},
            {"name": "Deck\u202f上\tv2.stl", "size": 1024},
        ]
    detail = {**THING, "file_count": count, "zip_data": {"files": rows}}
    captures = [_api(complete_path, detail)]
    if capture_empty:
        captures.append(_api("/api/things/42/files", []))
    result = run(browser(*captures))

    assert result.status == "partial"
    assert "the ZIP listing has rows the route could not read" in result.warnings
    assert result.markdown is not None
    result.markdown.encode("utf-8")
    assert "download:9" not in result.markdown
    assert not any(isinstance(block, Links) for block in result.blocks)
    stats = next(block for block in result.blocks if isinstance(block, Table))
    readable_count = 2 if names_survive else 0
    if count == readable_count:
        assert ["Files", str(count)] in stats.rows
    else:
        assert not any(row[0] == "Files" for row in stats.rows)
        assert (
            f"the published file count ({count}) differs from the ZIP listing "
            f"({readable_count} readable names)"
        ) in result.warnings
    if names_survive:
        assert "## Files (2)\n\n- hull v2.stl\n- Deck 上 v2.stl\n" in result.markdown
        [observation] = result.evidence["files"]
        assert observation.source == f"observed:{complete_path}/zip_data/files"
        assert observation.value == (
            tv.ResourceFile("hull v2.stl"),
            tv.ResourceFile("Deck 上 v2.stl"),
        )
    else:
        assert "## Files (" not in result.markdown
        assert "files" not in result.evidence


def test_run_writes_the_captured_answers():
    br = browser(
        _api("/api/v2/things/42/complete", THING), _api("/api/things/42/files?page=1", FILES)
    )
    res = run(br)
    assert res.status == "ok" and res.engine_id == "stealth" and res.title == "Test Holder"
    assert "## Files (2)" in res.markdown and res.warnings == []
    assert len(res.blocks) == 3 and res.final_url == URL
    opts = br.opts[0]
    assert [m.url_contains for m in opts.capture] == [
        "/api/v2/things/42/complete",
        "/api/things/42/files",
    ]
    assert opts.capture_ms == tv.WAIT_MS and not opts.cookies


@pytest.mark.parametrize("downloads", [None, 1200])
def test_route_publishes_required_capture_evidence(paths: Paths, downloads: int | None) -> None:
    thing = dict(THING)
    thing.pop("download_count")
    if downloads is not None:
        thing["download_count"] = downloads
    files = [dict(row, id=i) for i, row in enumerate(FILES, 1)]
    br = browser(_api("/api/v2/things/42/complete", thing), _api("/api/things/42/files", files))
    router, rec = _core(paths)
    router.chains = chains.http_only([])
    router.chains = replace(
        router.chains,
        sites=(chains.Site("www.thingiverse.com/thing:*", route=tv.NAME, browser=br.id),),
    )
    router.slots[br.id] = chains.Slot(br, "free")
    router.routes[tv.NAME] = tv.ThingiverseRoute()
    try:
        env, result = asyncio.run(
            router.fetch_envelope(
                URL,
                opts=chains.RequestOpts(
                    intent=Intent("resource", ("likes", "collects", "downloads"))
                ),
            )
        )
        assert result.step == "route:thingiverse"
        assert env.status == ("partial" if downloads is None else "ok")
        assert env.extraction is not None
        fields = env.extraction.fields
        assert fields["likes"].value == 58468 and fields["collects"].value == 12
        assert fields["file_count"].value == 2 and fields["downloads"].value == downloads
        assert fields["downloads"].state == ("missing" if downloads is None else "present")
        assert isinstance(records := fields["files"].value, list)
        assert [(r.name, r.id) for r in records] == [("AA-Base.stl", "1"), ("big.stl", "2")]
        assert env.available_on_request is not None
        assert len(env.available_on_request.items) == 2
        assert len(br.opts) == 1
    finally:
        rec.close()


@pytest.mark.parametrize("barrier", [False, True])
def test_route_projects_licence_and_obeys_confirmed_wall(paths: Paths, barrier: bool) -> None:
    br = browser(_api("/api/v2/things/42/complete", THING), _api("/api/things/42/files", FILES))
    if barrier:
        assert isinstance(br.reply, EngineReply)
        br.reply = replace(
            br.reply, html="<main><h1>Sign in</h1><form><input type='password'></form></main>"
        )
    router, recorder = _core(paths)
    router.chains = replace(
        chains.http_only([]),
        sites=(chains.Site("www.thingiverse.com/thing:*", route=tv.NAME, browser=br.id),),
    )
    router.slots[br.id] = chains.Slot(br, "free")
    router.routes[tv.NAME] = tv.ThingiverseRoute()
    try:
        opts = chains.RequestOpts(intent=Intent("resource", ("licence",)))
        env, result = asyncio.run(router.fetch_envelope(URL, opts=opts))
        assert env.extraction
        assert br.calls == [URL] and len(result.attempts) == 1
        if barrier:
            assert env.status == result.attempts[0].outcome == "blocked"
            assert env.extraction.fields["barrier"].value == "login required"
            assert not (env.markdown or env.blocks or env.available_on_request)
        else:
            assert env.status == "ok"
            assert env.extraction.fields["licence"].value == THING["license"]
    finally:
        recorder.close()


def test_answers_for_another_thing_or_a_bad_status_are_ignored():
    other = {**THING, "name": "Other thing"}
    br = browser(
        _api("/api/v2/things/420/complete", other),
        _api("/api/v2/things/42/complete/extra", other),
        _api("/api/v2/things/42/complete", {"error": "x"}, status=500),
        _api("/api/v2/things/42/complete", THING),
        _api("/api/v2/things/42/complete", other),
    )
    res = run(br)
    assert res.status == "partial" and res.title == "Test Holder"
    assert res.warnings == [
        "file sizes missing: the page's file list request did not answer",
        "the published file count (2) differs from the ZIP listing (1)",
    ]


def test_bad_json_is_skipped():
    bad = Captured(
        "https://www.thingiverse.com/api/v2/things/42/complete", 200, "application/json", b"{nope"
    )
    res = run(browser(bad, _api("/api/v2/things/42/complete", THING)))
    assert res.status == "partial"


@pytest.mark.parametrize(
    ("reply", "status", "reason"),
    [
        (browser(), "failed", "the page sent no thing data"),
        (browser(status="blocked", http=403), "blocked", "HTTP 403"),
        (
            browser(_api("/api/v2/things/42/complete", THING), status="not_found", http=404),
            "failed",
            "HTTP 404",
        ),
        (
            browser(_api("/api/v2/things/42/complete", {"id": 42})),
            "failed",
            "the page sent no thing data",
        ),
    ],
)
def test_failures_hand_over_to_the_chain(reply, status, reason):
    res = run(reply)
    assert (res.status, res.reason) == (status, reason)
    assert res.markdown == "" and res.blocks == []


@pytest.mark.parametrize(
    "capture",
    [
        _api("/api/v2/things/42/complete", {**THING, "id": 420}),
        _api("/api/v2/things/42/complete", {"id": 42, "name": "Error"}),
        _api("/api/v2/things/42/complete", {**THING, "error": True}),
        _api("/prefix/api/v2/things/42/complete", THING),
        _api("/api/v2/things/42/complete;other", THING),
        Captured(
            "https://wrong.test/api/v2/things/42/complete",
            200,
            "application/json",
            json.dumps(THING).encode(),
        ),
    ],
)
def test_capture_identity_and_shape_before_selecting_first_answer(capture: Captured) -> None:
    res = run(browser(capture))
    assert res.status == "failed" and not res.blocks
    valid = _api("/api/v2/things/42/complete", {**THING, "name": "Expected"})
    assert run(browser(capture, valid)).title == "Expected"


def test_failed_page_and_unrelated_file_lists() -> None:
    valid = _api("/api/v2/things/42/complete", THING)
    assert run(browser(valid, http=503)).status == "failed"
    assert run(browser(valid, status="failed")).status == "failed"
    wrong = _api("/api/things/42/files", [{"name": "wrong", "thing_id": 420}])
    res = run(browser(valid, wrong, _api("/api/things/42/files", FILES)))
    assert "wrong" not in res.markdown and "AA-Base.stl" in res.markdown


@pytest.mark.parametrize("data", ["recorded", "blocked", "files-only", "incomplete", "complete"])
def test_public_listing_resource_response(paths: Paths, data: str) -> None:
    public_page = {
        "@context": "https://schema.org/",
        "@type": "Product",
        "url": URL,
        "mpn": "42",
        "name": "Test Holder",
        "description": "A printable test holder with three slots. " * 15,
        "mainEntityOfPage": {
            "@type": "CreativeWork",
            "url": URL,
            "author": {"name": "maker1", "url": "https://www.thingiverse.com/maker1"},
            "license": "https://creativecommons.org/licenses/by/4.0/",
            "interactionStatistic": [
                {"interactionType": "https://schema.org/LikeAction", "userInteractionCount": 24},
                {"interactionType": "https://schema.org/CommentAction", "userInteractionCount": 0},
            ],
        },
    }
    if data in {"recorded", "blocked", "files-only"}:
        captures = [_api("/api/v2/auth/view", {}, status=403)]
        if data == "files-only":
            captures.append(_api("/api/things/42/files", FILES))
    else:
        detail = {**THING, "description_html": public_page["description"], "details_parts": []}
        captures = [
            _api("/api/v2/things/42/complete", detail),
            _api("/api/things/42/files", FILES if data == "complete" else FILES[:1]),
        ]
    br = browser(*captures)
    assert isinstance(br.reply, EngineReply)
    br.reply = replace(
        br.reply,
        html=f'<script type="application/ld+json">{json.dumps(public_page)}</script>',
    )
    manifest = tomllib.loads((CORPUS.parent / "corpus.toml").read_text())
    original = next(case for case in manifest["case"] if case["id"] == "thingiverse-benchy")
    url = URL
    case = {**original, "expect": {**original["expect"], "must_contain": ["Test Holder"]}}
    if data == "recorded":
        case = original
        url = original["url"]
        br.reply = replace(
            br.reply,
            final_url=url,
            html=(CORPUS / original["id"] / "00.html").read_text(),
        )
    router, recorder = _core(paths)
    router.chains = replace(
        chains.http_only([]),
        sites=(chains.Site("www.thingiverse.com/thing:*", route=tv.NAME, browser=br.id),),
    )
    router.slots[br.id] = chains.Slot(br, "free")
    router.routes[tv.NAME] = tv.ThingiverseRoute()
    router.cache = Cache(paths.cache, router.chains)
    try:

        async def fetch_pair():
            first, result = await router.fetch_envelope(url)
            cached, _ = await router.fetch_envelope(url)
            return first, result, cached

        env, result, cached = asyncio.run(fetch_pair())
        assert (
            set(failures(case, env, result.attempts, None))
            == {
                "recorded": {"status", "file-list", "counts"},
                "blocked": {"status", "file-list", "counts"},
                "files-only": {"status", "counts"},
                "incomplete": {"status"},
                "complete": set(),
            }[data]
        )
        assert br.calls == [url] and env.cost.cost_class == "free" and env.cost.credits == 0
        assert cached.from_cache and cached.engine == env.engine and cached.status == env.status
        assert cached.markdown == env.markdown and cached.blocks == env.blocks
        designer = "CreativeTools" if data == "recorded" else "maker1"
        assert f"Designer:** [{designer}]" in env.markdown
        if data == "recorded":
            assert "Likes " in env.markdown
            assert not any(isinstance(block, Links) for block in env.blocks)
        elif data == "blocked":
            assert "Likes 24, Comments 0" in env.markdown
            assert not any(isinstance(block, Links) for block in env.blocks)
        else:
            assert "AA-Base.stl" in env.markdown
            assert ("big.stl" in env.markdown) == (data in {"complete", "files-only"})
    finally:
        router.cache.close()
        recorder.close()


@pytest.mark.parametrize(
    ("count", "source", "expected_failures"),
    [
        (None, "zip", {"status"}),
        (2, "zip", {"status"}),
        (0, "zip", {"status"}),
        (3, "zip", {"status"}),
        (0, "empty", {"file-list"}),
        (2, "files", set()),
    ],
    ids=["missing-count", "matching-count", "zero-count", "wrong-count", "empty", "files"],
)
def test_empty_file_capture_with_detail(
    paths: Paths, count: int | None, source: str, expected_failures: set[str]
) -> None:
    manifest = tomllib.loads((CORPUS.parent / "corpus.toml").read_text())
    case = next(case for case in manifest["case"] if case["id"] == "thingiverse-benchy")
    url = case["url"]
    found = url.rsplit(":", 1)[1]
    complete_path = f"/api/v2/things/{found}/complete"
    files_path = f"/api/things/{found}/files"
    detail = {
        **THING,
        "id": int(found),
        "name": "3DBenchy",
        "public_url": url,
        "description_html": "<p>" + "A printable model for testing a 3D printer. " * 15 + "</p>",
        "details_parts": [],
        "zip_data": {
            "files": []
            if source == "empty"
            else [
                {
                    "name": "zip-hull.stl",
                    "size": 1024,
                    "public_url": "https://www.thingiverse.com/download:9",
                },
                {"name": "zip-deck.stl"},
                {"name": 17},
                {"name": " "},
            ]
        },
    }
    if count is None:
        detail.pop("file_count")
    else:
        detail["file_count"] = count
    br = browser(_api(complete_path, detail), _api(files_path, FILES if source == "files" else []))
    assert isinstance(br.reply, EngineReply)
    br.reply = replace(br.reply, final_url=url, html=(CORPUS / case["id"] / "00.html").read_text())
    router, recorder = _core(paths)
    router.chains = replace(
        chains.http_only([]),
        sites=(chains.Site("www.thingiverse.com/thing:*", route=tv.NAME, browser=br.id),),
    )
    router.slots[br.id] = chains.Slot(br, "free")
    router.routes[tv.NAME] = tv.ThingiverseRoute()
    try:
        env, result = asyncio.run(router.fetch_envelope(url))
        assert br.calls == [url]
        assert set(failures(case, env, result.attempts, None)) == expected_failures
        if source == "zip":
            assert "## Files (2)\n\n- zip-hull.stl\n- zip-deck.stl\n" in env.markdown
            assert "ZIP listing" in env.markdown and "download:9" not in env.markdown
            assert not any(isinstance(block, Links) for block in env.blocks)
            assert env.status == "partial"
            assert any("empty" in warning and "ZIP" in warning for warning in env.warnings)
            stats = next(block for block in env.blocks if isinstance(block, Table))
            assert (["Files", "2"] in stats.rows) == (count == 2)
            assert all(row[0] != "Files" or row[1] == "2" for row in stats.rows)
            assert all(f"Files {n}" not in env.markdown for n in (0, 3))
            if count is None:
                assert any("file count is missing" in warning for warning in env.warnings)
            elif count != 2:
                assert any(f"published file count ({count})" in warning for warning in env.warnings)
            [observation] = run(br, url).evidence["files"]
            assert observation.source == f"observed:{complete_path}/zip_data/files"
            assert observation.value == (
                tv.ResourceFile("zip-hull.stl"),
                tv.ResourceFile("zip-deck.stl"),
            )
        elif source == "empty":
            assert env.status == "ok" and "Files 0" in env.markdown
            assert "## Files (" not in env.markdown and not env.warnings
        else:
            assert env.status == "ok" and "## Files (2)" in env.markdown
            assert "zip-hull.stl" not in env.markdown and not env.warnings
            assert any(isinstance(block, Links) for block in env.blocks)
    finally:
        recorder.close()


class CaptureReplay(ReplayPage):
    def __init__(
        self, events: list[tuple[float, Captured, dict[str, str]]], *, navigation_s: float = 0
    ) -> None:
        super().__init__(initial="", rendered="", delay=0)
        self.navigation_s = navigation_s
        self.load_s = 0.0
        self.stalled_url = ""
        self.cancelled_body = False
        self.events = iter(events)
        self.pending = next(self.events, None)
        self.delivered: list[int] = []
        self.closed = False

    def on(self, event: str, _: Any) -> None:
        assert event == "response"
        self.listener = _

    async def advance(self, seconds: float) -> None:
        self.now += seconds
        while self.pending and self.pending[0] <= round(self.now - 10, 6):
            _, capture, headers = self.pending

            async def body(capture: Captured = capture) -> bytes:
                if capture.url == self.stalled_url:
                    try:
                        await asyncio.Future()
                    finally:
                        self.cancelled_body = True
                return capture.body

            self.listener(
                SimpleNamespace(url=capture.url, status=capture.status, headers=headers, body=body)
            )
            self.delivered.append(capture.status)
            self.pending = next(self.events, None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    async def goto(self, url: str, **kwargs: Any) -> SimpleNamespace:
        response = await super().goto(url, **kwargs)
        if self.navigation_s:
            await self.advance(self.navigation_s)
        return response

    async def wait_for_load_state(self, state: str, *, timeout: float = 0, **_: Any) -> None:
        assert state == "load"
        await self.advance(min(self.load_s, timeout / 1000))
        if self.load_s > timeout / 1000:
            raise TimeoutError

    async def close(self) -> None:
        self.closed = True


def _replay_browser(monkeypatch: pytest.MonkeyPatch, page: CaptureReplay) -> _browser.PageBrowser:
    engine = _browser.PageBrowser(EngineContext("browser", "test"))

    async def ensure() -> CaptureReplay:
        return page

    monkeypatch.setattr(engine, "_ensure", ensure)
    monkeypatch.setattr(_browser, "time", SimpleNamespace(monotonic=lambda: page.now))
    monkeypatch.setattr(
        _browser, "asyncio", SimpleNamespace(**(vars(asyncio) | {"sleep": page.advance}))
    )
    return engine


def test_listing_challenge_returns_clear_block(
    monkeypatch: pytest.MonkeyPatch, paths: Paths
) -> None:
    response = json.loads((HERE / "thingiverse-challenge.json").read_text())
    url = response["url"]
    headers = response["headers"]
    capture = Captured(url, response["status"], headers["content-type"], response["body"].encode())
    page = CaptureReplay([(0.1, capture, headers)], navigation_s=0.1)
    engine = _replay_browser(monkeypatch, page)
    router, recorder = _core(paths)
    router.chains = replace(
        chains.http_only([]),
        sites=(chains.Site("www.thingiverse.com/thing:*", route=tv.NAME, browser=engine.id),),
    )
    router.slots[engine.id] = chains.Slot(engine, "free")
    router.routes[tv.NAME] = tv.ThingiverseRoute()
    try:
        env, result = asyncio.run(router.fetch_envelope(f"{url}/files"))
    finally:
        recorder.close()

    assert page.navigations == [url] and page.closed
    assert env.status == "blocked" and result.step == "route:thingiverse"
    assert env.warnings == ["thingiverse: Cloudflare challenge blocked access (HTTP 403)"]
    assert not (env.markdown or env.blocks)


@pytest.mark.parametrize(
    ("case", "expected_status", "stop_reason", "elapsed", "delivered"),
    [
        ("late", "ok", "usable-matches", 1.2, [403, 200, 200, 200]),
        ("missing", "partial", "wait-expired", 12.0, [200]),
        ("deadline", "partial", "deadline", 0.45, [200]),
        ("capture-limit", "failed", "capture-limit", 0.2, [403, 200]),
        ("wrong-shape", "ok", "usable-matches", 1.2, [200, 200, 200, 200]),
        ("challenge", "final", "challenge", 0.1, [403]),
        ("unmarked-view", "partial", "wait-expired", 12.0, [403, 200]),
    ],
)
def test_browser_capture_wait_and_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    expected_status: str,
    stop_reason: str,
    elapsed: float,
    delivered: list[int],
) -> None:
    detail = "/api/v2/things/42/complete"
    files = "/api/things/42/files"
    refused = _api(detail, {}, status=403)
    malformed = replace(_api(files, {}), body=b"synthetic-body-marker")
    valid_detail = _api(detail + "?synthetic-query-marker", THING)
    valid_files = _api(files, FILES)
    if case in ("challenge", "unmarked-view"):
        view = _api("/api/v2/auth/view", {}, status=403)
        headers = {"cf-mitigated": "challenge"} if case == "challenge" else {}
        events = [(0.1, view, headers), (0.2, valid_detail, {})]
    elif case in ("missing", "deadline"):
        events = [(0.1, valid_detail, {})]
    else:
        if case == "wrong-shape":
            refused = _api(detail, {**THING, "id": 123})
            malformed = _api(files, [{"name": "wrong.stl", "thing_id": 123}])
        events = [
            (0.1, refused, {}),
            (0.2, malformed, {}),
            (1.0, valid_detail, {}),
            (1.2, valid_files, {}),
        ]

    if case == "capture-limit":
        monkeypatch.setattr(_browser, "MAX_CAPTURES", 2)

    page = CaptureReplay(events)
    engine = _replay_browser(monkeypatch, page)
    caplog.set_level(logging.INFO, logger=_browser.__name__)
    ctx = context(
        URL, browser=engine, browser_id=engine.id, timeout_s=0.5 if case == "deadline" else 30.0
    )
    result = asyncio.run(tv.ThingiverseRoute().run(ctx))
    assert result.status == expected_status
    assert page.closed and page.delivered == delivered
    assert page.now - 10 == pytest.approx(elapsed)
    assert f"reason={stop_reason}" in caplog.text
    assert all(
        marker not in caplog.text
        for marker in (
            "synthetic-query-marker",
            "synthetic-body-marker",
            "https://",
            "/api/",
            "Test Holder",
        )
    )
    if case == "late":
        assert "target=thingiverse-detail status=403 ms=100" in caplog.text
        assert "target=thingiverse-files status=200 ms=200" in caplog.text
        assert "verdict=http-status" in caplog.text and "verdict=invalid-json" in caplog.text
        assert caplog.text.count("verdict=valid") == 2
    elif case == "wrong-shape":
        assert caplog.text.count("verdict=invalid-shape") == 2
    elif case == "challenge":
        assert result.block and result.no_cache and not result.markdown
        assert "target=thingiverse-view" in caplog.text


@pytest.mark.parametrize(
    ("timeout_s", "navigation_s", "later_files_s"), [(15.0, 4.0, 14.7), (0.5, 0.0, 0.42)]
)
@pytest.mark.parametrize("files_case", ["absent", "unusable", "recovered"])
def test_capture_preserves_counts_under_page_deadline(
    monkeypatch: pytest.MonkeyPatch,
    timeout_s: float,
    navigation_s: float,
    later_files_s: float,
    files_case: str,
) -> None:
    detail = _api("/api/v2/things/42/complete", {**THING, "zip_data": None})
    files_path = "/api/things/42/files"
    events = [(0.1, detail, {})]
    if files_case != "absent":
        events.append(
            (navigation_s + 0.2, _api(files_path, [{"name": "other.stl", "thing_id": 7}]), {})
        )
    if files_case == "recovered":
        events.append((later_files_s, _api(files_path, FILES), {}))
    page = CaptureReplay(events, navigation_s=navigation_s)
    engine = _replay_browser(monkeypatch, page)
    ctx = context(URL, browser=engine, browser_id=engine.id, timeout_s=timeout_s)

    result = asyncio.run(tv.ThingiverseRoute().run(ctx))

    assert page.closed and page.now - 10 < timeout_s
    assert result.markdown and "Likes 58,468" in result.markdown
    assert result.evidence["file_count"][0].value == 2
    assert "other.stl" not in result.markdown
    if files_case == "recovered":
        assert result.status == "ok" and "AA-Base.stl" in result.markdown
    else:
        assert result.status == "partial" and "files" not in result.evidence
        assert "file sizes missing: the page's file list request did not answer" in result.warnings


@pytest.mark.parametrize("load_s", [0.0, 5.0], ids=["pending-body", "load-timeout"])
def test_optional_browser_work_leaves_time_to_return_captures(
    monkeypatch: pytest.MonkeyPatch, load_s: float
) -> None:
    detail = _api("/api/v2/things/42/complete", {**THING, "zip_data": None})
    files = _api("/api/things/42/files", FILES)
    page = CaptureReplay([(0.1, detail, {}), (0.2, files, {})], navigation_s=0.3)
    page.load_s = load_s
    page.stalled_url = files.url
    engine = _replay_browser(monkeypatch, page)
    ctx = context(URL, browser=engine, browser_id=engine.id, timeout_s=0.5)

    result = asyncio.run(tv.ThingiverseRoute().run(ctx))

    assert page.closed and page.cancelled_body
    assert page.now - 10 == pytest.approx(0.45)
    assert result.status == "partial" and result.evidence["likes"][0].value == 58468


@pytest.mark.parametrize("target", ["detail", "files"])
def test_capture_tolerates_invalid_utf8_in_json_strings(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    detail = _api("/api/v2/things/42/complete", {**THING, "details_parts": []})
    files = _api("/api/things/42/files", FILES)
    if target == "detail":
        detail = replace(
            detail, body=detail.body.replace(b"fallback description", b"fallback \xffdescription")
        )
        expected = "fallback \ufffddescription"
    else:
        files = replace(files, body=files.body.replace(b"AA-Base.stl", b"AA-\xffBase.stl"))
        expected = "AA-\ufffdBase.stl"
    page = CaptureReplay([(0.1, detail, {}), (0.2, files, {})])
    engine = _replay_browser(monkeypatch, page)

    result = asyncio.run(
        tv.ThingiverseRoute().run(context(URL, browser=engine, browser_id=engine.id))
    )

    assert result.status == "ok"
    assert result.markdown and expected in result.markdown
    assert page.now - 10 == pytest.approx(0.2)


@pytest.mark.parametrize("has_zip", [False, True])
def test_mixed_files_keep_same_thing_rows(has_zip: bool) -> None:
    detail = {**THING, "file_count": 1, "zip_data": THING["zip_data"] if has_zip else None}
    siblings = [
        {**FILES[1], "thing_id": 99},
        {"size": 42},
        None,
        {"name": "errored.stl", "error": True},
    ]
    result = run(
        browser(
            _api("/api/v2/things/42/complete", detail),
            _api("/api/things/42/files", [{**FILES[0], "thing_id": 42}, *siblings]),
        )
    )
    assert result.status == "partial"
    assert result.warnings == ["the file list has rows the route could not read"]
    assert "## Files (1)" in result.markdown and "AA-Base.stl" in result.markdown
    assert not any(name in result.markdown for name in ("big.stl", "errored.stl", "zip-only.stl"))
    [observed] = result.evidence["files"]
    assert observed.source == "observed:/api/things/42/files"
    assert observed.value == (
        tv.ResourceFile("AA-Base.stl", "https://www.thingiverse.com/download:1"),
    )
    assert "Likes 58,468" in result.markdown and "Collects 12" in result.markdown
    assert "Downloads 1,200" in result.markdown


@pytest.mark.parametrize("gap_s", [0.0, 0.19, 0.2, 0.8, 15.0])
def test_paced_capture_shares_chain_route_deadline(
    monkeypatch: pytest.MonkeyPatch, gap_s: float
) -> None:
    detail = _api("/api/v2/things/42/complete", {**THING, "zip_data": None})
    files = _api("/api/things/42/files", {"unexpected": []})
    page = CaptureReplay([(0.1, detail, {}), (4.2, files, {})], navigation_s=4)
    engine = _replay_browser(monkeypatch, page)
    conf = replace(
        chains.http_only([]),
        sites=(
            chains.Site("www.thingiverse.com/thing:*", chain=(), route=tv.NAME, browser=engine.id),
        ),
    )

    async def run_paced() -> tuple[chains.ChainResult, float]:
        loop = asyncio.get_running_loop()
        paced_s = 0.0

        def clock() -> float:
            return page.now + paced_s

        async def wait(seconds: float) -> None:
            nonlocal paced_s
            paced_s += seconds
            # Give the loop a turn to enforce any deadline reached in the queue.
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        monkeypatch.setattr(loop, "time", clock)
        pacer = Pacer((gap_s, gap_s), clock=clock, sleep=wait)
        await pacer.wait(URL)  # Another request to this host has just started.
        runner = chains.Runner(
            conf,
            {engine.id: chains.Slot(engine, "free")},
            None,
            routes={tv.NAME: tv.ThingiverseRoute()},
            pacer=pacer,
        )
        started = clock()
        result = await runner.run(URL, 15.0)
        return result, clock() - started

    result, elapsed = asyncio.run(run_paced())

    [attempt] = result.attempts
    assert attempt.step == f"route:{tv.NAME}"
    if gap_s == 15.0:
        assert result.status == "error" and attempt.reason == "TimeoutError"
        assert page.navigations == []
        assert elapsed == pytest.approx(15.0)
    else:
        assert result.status == attempt.outcome == "partial"
        assert "Likes 58,468" in result.markdown and "Downloads 1,200" in result.markdown
        assert any("file sizes missing" in warning for warning in result.warnings)
        assert page.closed and page.delivered == [200, 200]
        assert elapsed == pytest.approx(14.8)


def test_cold_token_has_its_own_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    holder = TokenHolder()
    holder.set(b"fake-session")
    route = tv.ThingiverseRoute(holder)
    now = 10.0

    async def load(_: TokenHolder) -> tuple[str, float]:
        nonlocal now
        now += 18
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return "fake-token", float("inf")

    def reply(path: str) -> EngineReply:
        body = FILES if path.endswith("/files") else THING
        return EngineReply("ok", 200, path, "application/json", raw=json.dumps(body).encode())

    monkeypatch.setattr(route, "_load_app_token", load)
    fetcher = FakeFetcher("http", reply=reply)

    async def run() -> chains.ChainResult:
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)
        return await _api_runner(route, fetcher).run(URL, 15.0)

    result = asyncio.run(run())
    assert result.status == "ok" and "Test Holder" in result.markdown
    assert fetcher.calls == [tv.API + "/things/42", tv.API + "/things/42/files"]


class _PageMain:
    def select(self, html: str, url: str) -> str:
        return html


def _api_runner(route: tv.ThingiverseRoute, fetcher: FakeFetcher) -> chains.Runner:
    conf = replace(
        chains.http_only([fetcher.id]),
        sites=(chains.Site("www.thingiverse.com/*", route=tv.NAME),),
    )
    return chains.Runner(
        conf, {fetcher.id: chains.Slot(fetcher, "free")}, None, routes={tv.NAME: route}
    )


@pytest.mark.parametrize(
    ("path", "failure", "reason"),
    [
        ("/search?q=test", "stall", "Thingiverse API search timed out"),
        ("/search?q=test", "exception", "Thingiverse API search failed (ValueError)"),
        ("/search?q=test", "token", "Thingiverse token read timed out"),
        ("/thing:42", "token", "Thingiverse token read timed out"),
    ],
)
def test_api_deadline(
    monkeypatch: pytest.MonkeyPatch, path: str, failure: str, reason: str
) -> None:
    holder = TokenHolder()
    holder.set(b"fake-session")
    route = tv.ThingiverseRoute(holder)

    async def load(_: TokenHolder) -> tuple[str, float]:
        if failure == "token":
            await asyncio.Event().wait()
        return "fake-token", float("inf")

    async def fetch(*args: Any, **kwargs: Any) -> EngineReply:
        if failure == "stall":
            await asyncio.Event().wait()
        raise ValueError("private upstream text")

    monkeypatch.setattr(route, "_load_app_token", load)
    monkeypatch.setattr(tv, "_TOKEN_WAIT_S", 0.2)
    monkeypatch.setattr(tv, "_get", fetch)
    runner = _api_runner(route, FakeFetcher("http"))
    result = asyncio.run(runner.run(tv.SITE + path, 0.4))
    assert result.status == "error" and result.no_cache
    assert result.warnings == [f"{tv.NAME}: {reason}"]


@pytest.mark.parametrize(
    "failure", ["detail", "files", "challenge", "cut", "error", "exception", "denied"]
)
def test_thing_api_fallback(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    # Reduced from the public detail response, with a synthetic designer.
    detail = {
        "id": 3375798,
        "name": "Magnetic spring loaded PCB holder",
        "file_count": 5,
        "creator": {"name": "example-maker"},
    }
    url = f"{tv.SITE}/thing:3375798"
    holder = TokenHolder()
    holder.set(b"fake-session")
    monkeypatch.setattr(holder, "read", lambda _: b"fake-token")
    route = tv.ThingiverseRoute(holder)

    def reply(path: str) -> EngineReply:
        if failure == "exception":
            raise ValueError("private upstream text")
        if failure == "denied":
            return EngineReply("blocked", 403, path)
        if path.endswith("/files"):
            if failure == "challenge":
                return EngineReply("blocked", 403, path, cloudflare_challenge=True)
            if failure in {"cut", "error"}:
                return EngineReply(
                    "ok", 200, path, raw=b"[" if failure == "cut" else b'{"error":"x"}'
                )
        if failure == "detail" or path.endswith("/files"):
            raise TimeoutError
        return EngineReply("ok", 200, path, raw=json.dumps(detail).encode())

    fetcher = FakeFetcher("http", reply=reply)
    ctx = context(url, fetcher=fetcher, fetcher_id=fetcher.id)
    result = asyncio.run(route.run(ctx))
    assert result.no_cache
    if failure in {"files", "challenge", "cut", "error"}:
        assert result.status == "partial"
        assert "example-maker" in result.markdown and "Files 5" in result.markdown
        why = {
            "files": "timed out",
            "challenge": "unavailable (Cloudflare challenge, HTTP 403)",
        }.get(failure, "unavailable (unreadable response)")
        assert result.warnings == [f"Thingiverse API file list {why}"]
        assert len(fetcher.calls) == (3 if failure == "challenge" else 2)
        return
    assert result.status == "failed" and result.warnings == [result.reason]
    assert {"exception": "ValueError", "detail": "timed out", "denied": "HTTP 403"}[
        failure
    ] in result.reason
    assert "private upstream text" not in repr(result)
    product = {
        "@type": "Product",
        "url": url,
        "mpn": "3375798",
        "name": detail["name"],
        "description": "Original page text",
        "mainEntityOfPage": {"url": url, "author": detail["creator"]},
    }
    html = f'<script type="application/ld+json">{json.dumps(product)}</script>'
    extra = asyncio.run(route.enrich(ctx, html, url))
    assert extra and "example-maker" in extra.markdown and "PCB holder" in extra.markdown
    assert "Original page text" not in extra.markdown
    if failure == "denied":
        page = html + "<article>" + "Original page text. " * 100 + "</article>"
        fetcher.reply = lambda path: (
            EngineReply("ok", 200, path, "text/html", html=page) if path == url else reply(path)
        )
        runner = _api_runner(route, fetcher)
        monkeypatch.setattr(runner, "main", _PageMain())
        fallback = asyncio.run(runner.run(url, opts=chains.RequestOpts(intent=Intent("unknown"))))
        assert "Original page text" in fallback.markdown and "example-maker" in fallback.markdown
        assert fallback.status == "partial" and fallback.no_cache


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ("", ""),
        ("&page=2&per_page=3&sort=newest", "&page=2&per_page=3&sort=newest"),
        ("&sort=likes", "&sort=popular"),
        ("&sort=makes", "&sort=makes"),
        ("&sort=relevant", "&sort=relevant"),
        ("&sort=unknown&page=0&colour=red", ""),
    ],
)
def test_search_api(monkeypatch: pytest.MonkeyPatch, params: str, expected: str) -> None:
    # Reduced from the first hit of the live pcb clamp query. Display text,
    # designer and timestamp are placeholders.
    data = {
        "total": 997,
        "hits": [
            {
                "id": 12756,
                "name": "Example clamp",
                "creator": {"name": "example-maker"},
                "created_at": "2020-01-02T12:00:00+00:00",
                "like_count": 1326,
                "make_count": 54,
            }
        ],
    }
    holder = TokenHolder()
    holder.set(b"fake-session")
    monkeypatch.setattr(holder, "read", lambda _: b"fake-token")
    route = load(holder)[tv.NAME]
    cfg = chains.load(resolve(), use_local=False, env={})
    query = "?q=pcb+clamp&type=things" + params
    url = tv.SITE + "/search" + query
    for prefix in [tv.SITE + "/search", "https://thingiverse.com/search/"]:
        site = cfg.site_for(prefix + query)
        assert site and site.route == tv.NAME
        assert route.target(prefix + query) == url
    assert route.target(tv.SITE + "/searching" + query) is None
    fetcher = FakeFetcher("http", reply=EngineReply("ok", 200, url, raw=json.dumps(data).encode()))
    result = asyncio.run(route.run(context(url, fetcher=fetcher, fetcher_id=fetcher.id)))
    assert fetcher.calls == [tv.API + "/search/pcb%20clamp?type=things" + expected]
    assert not fetcher.opts[0].follow_redirects and fetcher.opts[0].bearer_token == "fake-token"
    if "unknown" in params:
        assert result.status == "partial"
        assert [warning.split()[-1] for warning in result.warnings] == ["sort", "page", "colour"]
    else:
        assert result.status == "ok" and not result.warnings
    assert "997 total" in result.markdown
    assert "[Example clamp](https://www.thingiverse.com/thing:12756)" in result.markdown
    assert "example-maker | Likes 1326 | Makes 54 | 2020-01-02" in result.markdown
    assert isinstance(result.blocks[0], Table) and result.blocks[0].rows[0][-2] == "54"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"hits": [], "total": 0}, "ok"),
        ({"hits": [None], "total": 1}, "partial"),
        ({"hits": [{"id": 1, "name": "Example"}], "total": 1}, "partial"),
        ({"hits": "wrong", "total": 0}, "final"),
        ({"error": "not a search"}, "final"),
    ],
)
def test_search_shapes(body: object, status: str) -> None:
    ctx = context(tv.SITE + "/search?q=test")
    result = tv._search_result(ctx, json.dumps(body).encode(), [])
    assert result.status == status
    if status == "ok":
        assert "No results" in result.markdown
