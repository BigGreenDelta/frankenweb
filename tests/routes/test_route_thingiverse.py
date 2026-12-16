"""The Thingiverse route: thing ids, the Markdown and blocks, and the captured API answers.

THING and FILES are the shapes of the page's own /api/v2/things/<id>/complete and
/api/things/<id>/files answers, with made-up values (ported from the fork's route
tests, commit 7ec3d32).
"""

import asyncio
import json
import tomllib
from dataclasses import replace

import pytest
from routefakes import CORPUS, context
from test_core import _core

from frankenweb import chains
from frankenweb.cache import Cache
from frankenweb.corpus.score import failures
from frankenweb.engines.base import Captured, EngineReply, ReplyStatus
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.envelope.types import Links, Table
from frankenweb.extraction import Intent
from frankenweb.paths import Paths
from frankenweb.routes import thingiverse as tv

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
