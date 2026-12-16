"""Offline caller regressions for extraction, cached traversal and recovery."""

import asyncio
import json
from dataclasses import replace

import pytest
from public_app import authenticated
from starlette.testclient import TestClient
from test_core import _core
from test_extraction_fallback import items
from test_payloads import CSV_URL, URL, Source, doc
from test_recovery import FILE, MODEL, ReplayPage, app, browser, html, reply
from test_web_mcp import HEAD, rpc

from frankenweb import cache, chains, extraction
from frankenweb.engines.base import Captured, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.envelope import budget
from frankenweb.envelope.render import parse_options, render
from frankenweb.paths import Paths


@pytest.mark.parametrize("metadata_matches", [True, False])
def test_dataset_from_primary_structured_distribution(paths: Paths, metadata_matches: bool) -> None:
    metadata = {
        "@type": "Dataset",
        "name": "Orchard inventory" if metadata_matches else "Garden inventory",
        "distribution": {
            "@type": "DataDownload",
            "name": "orchard.csv",
            "contentUrl": "/files/orchard.csv",
        },
    }
    body = (
        f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
        '<main><h1>Orchard inventory</h1><a href="/files/orchard.csv">orchard.csv</a></main>'
    )
    response = reply(body)
    router, source = app(paths, response)
    intent = extraction.Intent("resource")
    env, result = asyncio.run(
        router.fetch(response.final_url, opts=chains.RequestOpts(intent=intent))
    )
    assert source.calls == [response.final_url]
    fields = env["extraction"]["fields"]
    if metadata_matches:
        assert result.status == "ok" and env["extraction"]["kind"] == "resource"
        assert fields["files"]["value"][0]["name"] == "orchard.csv"
        assert fields["files"]["value"][0]["href"] == "https://example.test/files/orchard.csv"
        assert fields["files"]["sources"] == [
            "json-ld:primary/distribution",
            "html:download links named in distribution",
        ]
        assert fields["licence"]["state"] == "missing"
    else:
        assert result.status == "partial" and fields["files"]["state"] == "missing"


def test_titled_loading_indicator_is_incomplete(paths: Paths) -> None:
    page = reply("<main><h1>Orchard maps</h1><div aria-busy='true'>Loading...</div></main>")
    router, source = app(paths, page)
    env, result = asyncio.run(router.fetch(page.final_url))
    assert result.status != "ok"
    assert env["extraction"]["kind"] == "unknown"
    assert source.calls == [page.final_url]


def test_matching_article_metadata_keeps_structural_evidence(paths: Paths) -> None:
    page = reply(
        '<script type="application/ld+json">'
        '{"@type":"NewsArticle","headline":"Pruning guidance"}</script>'
        '<nav><a href="/login">Sign in to continue</a></nav>'
        "<main><article><h1>Pruning guidance</h1><p>"
        + "Remove damaged branches first and collect the cuttings for compost. " * 12
        + "</p></article></main>"
    )
    router, source = app(paths, page)
    env, result = asyncio.run(router.fetch(page.final_url))
    assert result.status == "ok"
    assert env["extraction"]["confidence"] == "high"
    assert source.calls == [page.final_url]


def test_cached_crawl_site_preserves_exclusions_without_capabilities(paths: Paths) -> None:
    children = [
        "/manual",
        "/page.asp",
        "/page.shtml",
        "/index.cfm",
        "/en/3.14",
        "/library/v2.0",
        "/user/john.smith",
    ]
    page = reply(
        '<main><h1>Map room</h1><a download="map.csv" href="/export">Map export</a>'
        '<a href="/guide.pdf">PDF guide</a><a href="/map.zip">Archive</a>'
        + "".join(f'<a href="{path}">Reference manual {path}</a>' for path in children)
        + "</main>",
        URL,
    )

    class Site(Source):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            if url == URL:
                return await super().fetch(url, opts)
            assert url in targets
            self.urls.append(url)
            return reply("<h1>Reference manual</h1>", url)

    targets = ["https://models.example.test" + path for path in children]
    source = Site(page)
    router, recorder = _core(paths, source)
    router.cache = cache.Cache(paths.cache, chains.http_only(["http"]))
    try:
        with TestClient(authenticated(router), base_url="http://localhost", headers=HEAD) as web:
            for client in ("first", "second"):
                result = rpc(
                    web,
                    "tools/call",
                    name="crawl_site",
                    client=client,
                    arguments={"url": URL, "max_pages": 12, "max_depth": 1, "format": "json"},
                )[-1]["result"]
                assert not result["isError"], result
                root, *manuals = json.loads(result["content"][0]["text"])["results"]
                assert root["from_cache"] == (client == "second")
                assert bool(root.get("available_on_request")) == (client == "first")
                assert [manual["url"] for manual in manuals] == targets
        assert source.urls == [URL, *targets]
    finally:
        router.cache.close()
        recorder.close()


@pytest.mark.parametrize("format", ["markdown", "json", ["markdown", "json"]])
def test_large_listing_evidence_respects_budgets_and_body_cursor(
    paths: Paths, format: str | list[str]
) -> None:
    router, source = app(paths, reply(items(64), URL))
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    try:
        env, result = asyncio.run(router.fetch_envelope(URL, 5, [], chains.RequestOpts()))
        assert result.cache_ref and env.extraction
        entries = env.extraction.fields["entries"].value
        assert isinstance(entries, list) and len(entries) == 64
        small = parse_options({"format": format, "max_chars": 500})
        first = render(env, small, result.cache_ref)
        assert first.chars <= 500 and first.truncated and first.next_cursor
        assert "Extracted evidence omitted by max_chars" in first.warnings
        assert all("## Extracted evidence" not in text for text in first.texts)
        if "json" in small.formats:
            assert "extraction" not in doc(first.texts[-1])
        following = render(env, replace(small, cursor=first.next_cursor), result.cache_ref)
        assert following.chars and following.next_cursor != first.next_cursor
        assert "Extracted evidence omitted by max_chars" not in following.warnings
        bounded = render(
            env, parse_options({"format": format, "max_response_bytes": 4096}), result.cache_ref
        )
        assert sum(len(text.encode()) for text in bounded.texts) <= 4096
        assert bounded.truncated and "Response limited by max_response_bytes" in bounded.warnings
        complete = render(env, parse_options({"format": format}), result.cache_ref)
        if "json" in small.formats:
            assert len(doc(complete.texts[-1])["extraction"]["fields"]["entries"]["value"]) == 64
        if "markdown" in small.formats:
            assert "## Extracted evidence" in complete.texts[0]
            assert "name: Garden tools for seasonal planting 63" in complete.texts[0]
            assert "{'name':" not in complete.texts[0]
        assert source.calls == [URL]
    finally:
        router.cache.close()


def test_scan_limit_without_attachments_has_no_inventory(paths: Paths) -> None:
    source = Source(reply(items(300), URL))
    router, recorder = _core(paths, source)
    try:
        with TestClient(authenticated(router)) as web:
            response = web.post("/v0/fetch", json={"url": URL, "format": ["markdown", "json"]})
            assert response.status_code == 200, response.text
            markdown, output = response.json()["blocks"]
            assert "## Available on request" not in markdown
            assert "available_on_request" not in doc(output)
            assert not router.payload_inventory.parents
        assert source.urls == [URL]
    finally:
        recorder.close()


@pytest.mark.parametrize("format", ["json", ["markdown", "json"]])
def test_caller_budget_preserves_manifest_and_whole_payload_rows(
    paths: Paths, format: str | list[str]
) -> None:
    rows = [[f"orchard-{i}", str(i)] for i in range(60)]
    recorded = Captured(
        CSV_URL,
        200,
        "text/csv",
        ("Tree,Count\n" + "\n".join(",".join(row) for row in rows)).encode(),
        public=True,
    )
    links = "".join(
        f'<a download="map-{i}.geojson" href="/files/map-{i}.geojson">Map {i}</a>'
        for i in range(20)
    )
    page = reply(f"<main><h1>Orchard maps</h1>{links}</main>", URL)
    source = Source(replace(page, captured=[recorded]))
    router, recorder = _core(paths, source)
    try:
        with TestClient(authenticated(router)) as web:
            args = {"url": URL, "format": format, "max_response_bytes": 4096}
            response = web.post("/v0/fetch", json=args)
            assert response.status_code == 200, response.text
            blocks = response.json()["blocks"]
            assert sum(len(block.encode()) for block in blocks) <= 4096
            result = doc(blocks[-1])
            listing = result["available_on_request"]
            assert len(listing["items"]) == 5 and listing["omitted"] == 16
            response = web.post(
                "/v0/read_payload",
                json={
                    "result": listing["result"],
                    "id": listing["items"][0]["id"],
                    "format": "json",
                    "max_response_bytes": 1024,
                },
            )
            assert response.status_code == 200, response.text
            block = response.json()["blocks"][0]
            assert len(block.encode()) <= 1024
            picked = doc(block)
            table = picked["blocks"][0]
            assert table["columns"] == ["Tree", "Count"]
            assert 0 < len(table["rows"]) < len(rows)
            assert table["rows"] == rows[: len(table["rows"])]
            assert picked["truncated"] and picked["next_cursor"] is None
        assert source.urls == [URL]
    finally:
        recorder.close()


def test_signed_and_private_attachment_urls_stay_out_of_shared_results(paths: Paths) -> None:
    page = reply(
        "<main><h1>Map room</h1>"
        '<a download href="/export?label=synthetic-hidden">Map export</a>'
        '<a href="/preview?sig=synthetic-signing">Preview</a>'
        '<a href="/private/map.csv">Alternative map</a>'
        '<a href="/manual?part=1">Reference manual</a></main>',
        URL,
    )
    source = Source(page)
    router, recorder = _core(paths, source)
    router.cache = cache.Cache(paths.cache, chains.http_only(["http"]))
    try:
        with TestClient(authenticated(router)) as web:
            for hit in (False, True):
                response = web.post("/v0/fetch", json={"url": URL, "format": "json"})
                result = doc(response.json()["blocks"][0])
                assert result["from_cache"] == hit
                assert "/manual?part=1" in result["markdown"]
                for target in ("synthetic-hidden", "synthetic-signing", "/private/map.csv"):
                    assert target not in json.dumps(result)
        stored = router.cache.get(cache.make_key(URL))
        assert stored
        for target in ("synthetic-hidden", "synthetic-signing", "/private/map.csv"):
            assert target not in json.dumps(stored.envelope)
        assert source.urls == [URL]
    finally:
        router.cache.close()
        recorder.close()


def test_recovery_accepts_same_value_after_layout_shift(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = MODEL.replace("<p>Likes", "<p>Fixture notes</p><p>Likes").replace(
        "<tbody></tbody>", f"<tbody><tr><td>{FILE}</td></tr></tbody>"
    )
    page = ReplayPage(html(MODEL), html(final), 0.1)
    initial = reply(MODEL)
    router, _ = app(paths, initial, browser(monkeypatch, page))
    opts = chains.RequestOpts(intent=extraction.Intent("resource", ("likes",)))
    env, result = asyncio.run(router.fetch(initial.final_url, opts=opts))
    assert result.status == "ok"
    fields = env["extraction"]["fields"]
    assert fields["likes"]["value"] == 12
    assert fields["likes"]["sources"][0].endswith("/p[2]")
    assert fields["files"]["value"][0]["name"] == "base.stl"
    assert len(page.waits) == 1


def test_recovery_charges_captures_against_both_attempts(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(budget, "MAX_BYTES", 700)
    initial = reply(MODEL)
    final = reply(MODEL.replace("<tbody></tbody>", f"<tbody><tr><td>{FILE}</td></tr></tbody>"))
    final.captured = [
        Captured(
            "https://example.test/data.csv",
            200,
            "text/csv",
            b"Tree,Count\n" + b"orchard,12\n" * 49,
            public=True,
        )
    ]
    assert len(final.html.encode()) + len(final.captured[0].body) > 700 - len(initial.html.encode())
    rendered = FakeBrowser("browser", reply=final)
    router, source = app(paths, initial)
    router.slots["browser"] = chains.Slot(rendered, "free")
    env, result = asyncio.run(router.fetch(initial.final_url))
    assert result.status == "partial"
    assert any("response size limit" in warning for warning in env["warnings"])
    assert env["extraction"]["fields"]["files"]["state"] == "missing"
    assert source.calls == rendered.calls == [initial.final_url]
