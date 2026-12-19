"""Public route paging through Core, synthetic sessions and a persistent cache."""

import json
import re

import jsonschema
import pytest
import test_route_aliexpress as ali
from public_app import authenticated
from starlette.testclient import TestClient
from test_route_sessions import Reader, combined

from frankenweb import chains, stats
from frankenweb.engines.base import EngineReply
from frankenweb.envelope import cursor
from frankenweb.envelope.schema import envelope_schema
from frankenweb.paths import Paths

VALIDATOR = jsonschema.Draft202012Validator(envelope_schema())


def envelope(block: str) -> dict:
    doc = json.loads(block)
    VALIDATOR.validate(doc)
    return doc


@pytest.mark.parametrize("signed_in", [False, True])
@pytest.mark.parametrize(
    ("pid", "count", "regular", "sale"),
    [(ali.WELCOME, 1, 12.04, 4.89), (ali.A, 7, 160.49, 128.39)],
)
def test_route_pages_keep_skus_prices_and_scope(
    paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
    signed_in: bool,
    pid: str,
    count: int,
    regular: float,
    sale: float,
) -> None:
    url = ali.url(pid)
    capture = ali.marked_pdp(pid) if signed_in else ali.pdp_capture(pid)
    browser = ali.Browser(ali.page(capture, final=url))
    runner, _ = ali.shipped_runner(browser)
    desc = ali.Desc(pid)
    runner.engines["scrapling-http"] = chains.Slot(desc, "free")
    reader = Reader(ali.COOKIES)
    statuses = []
    with combined(paths, runner, reader) as (app, entries, _, pace):
        if not signed_in:
            app.sessions = None
        lookups = []
        original = entries.entry

        def entry(ref, cached_at):
            lookups.append((ref, cached_at))
            return original(ref, cached_at)

        monkeypatch.setattr(entries, "entry", entry)
        with TestClient(authenticated(app)) as client:

            def post(fmt, status=200, **options):
                request = {"url": url, "format": fmt, **options}
                response = client.post("/v0/fetch", json=request)
                assert response.status_code == status
                statuses.append({200: "ok", 410: "cursor_expired", 422: "bad_request"}[status])
                return response.json().get("blocks", [])

            # Cross formats at a nonzero body offset. Rejoin without overlap.
            first = envelope(post("json", max_chars=125)[0])
            assert first["engine"]["step"] == "route:aliexpress-item" and not first["from_cache"]
            token = first["next_cursor"]
            pointer = cursor.decode(token)
            assert re.fullmatch(r"[a-f0-9]{64}\.[a-f0-9]{16}", pointer.entry)
            (rest,) = post("markdown", fields=["body"], cursor=token, fresh=True)
            full = envelope(post("json")[0])
            assert full["from_cache"] and full["blocks"] == first["blocks"]
            assert first["markdown"] + rest.partition("\n---\n\n")[2] == full["markdown"]
            md, js = post(["markdown", "json"], fields=["blocks.variants"], cursor=token)
            only = envelope(js)
            assert set(only) == {"url", "schema_version", "blocks"}
            (variants,) = only["blocks"]
            assert variants == next(b for b in first["blocks"] if b["type"] == "variants")
            assert ("your own" if signed_in else "regular prices only") in variants["prices"]
            assert md.count("Prices: " + variants["prices"]) == 1
            assert md.count("| sku |") == 1 and "| asin |" not in md
            rows = variants["rows"]
            assert len(rows) == len({r["sku"] for r in rows}) == count
            for row in rows:
                assert row["sku"] and md.count(row["sku"]) == 1
                assert row["price"] == {"amount": sale if signed_in else regular, "currency": "GBP"}
                assert row["was"] == ({"amount": regular, "currency": "GBP"} if signed_in else None)
            assert f"{sale if signed_in else regular} GBP" in md
            if not signed_in:
                assert str(sale) not in md + js
            for changes in (
                {"ocr": True},
                {"wait_ms": 1},
                {"wait_for": "#x"},
                {"url": ali.url(ali.B)},
            ):
                post("json", 410, cursor=token, fresh=True, **changes)
            post("markdown", 422, cursor="broken", fresh=True)
            if signed_in:
                reader.available = False
                post("json", 410, cursor=token, fresh=True)
            assert lookups == [(pointer.entry, first["cached_at"])] * 2
            assert browser.calls == [url] and len(desc.calls) == 1
            assert pace.calls == [url, *desc.calls]
    recorded = list(reversed(stats.recent(paths.stats_db, 30)))
    assert [r["status"] for r in recorded] == statuses
    assert [r["cache_hit"] for r in recorded[:4]] == [0, 1, 1, 1]
    assert all(not r["engines_tried"] and not r["credits"] for r in recorded[1:])


@pytest.mark.parametrize("case", ["direct", "redirect-in", "redirect-out"])
def test_route_only_policy_applies_to_persistent_http_pages(paths: Paths, case: str) -> None:
    item = ali.url(ali.WELCOME)
    generic = "https://example.test/link"
    requested = generic if case == "redirect-in" else item
    final = generic if case == "redirect-out" else item
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.WELCOME), final=item))
    runner, http = ali.shipped_runner(browser)
    http.reply = EngineReply("ok", 200, final, "text/html", html=ali.RENDERED)
    request = {"url": requested, "format": "json"}
    with combined(paths, runner, Reader([])) as (old, _, _, _):
        old.chains = chains.http_only([http.id])
        old.sessions = None
        with TestClient(authenticated(old)) as client:
            response = client.post("/v0/fetch", json=dict(request, max_chars=100))
            token = envelope(response.json()["blocks"][0])["next_cursor"]
            assert token
    with combined(paths, runner, Reader([])) as (app, _, _, pace):
        app.sessions = None
        if requested == item:
            app.slots[http.id] = chains.Slot(ali.Desc(ali.WELCOME), "free")
        with TestClient(authenticated(app)) as client:
            for fresh in (False, True):
                opts = dict(request, format="markdown", cursor=token, fresh=fresh)
                assert client.post("/v0/fetch", json=opts).status_code == 410
            assert http.calls == [requested] and not pace.calls and not browser.calls
            response = client.post("/v0/fetch", json=request)
            clean = envelope(response.json()["blocks"][0])
            assert not clean["from_cache"] and "0.99" not in clean["markdown"]
            if requested == item:
                assert browser.calls == [item] and "regular prices only" in clean["markdown"]
            else:
                assert clean["status"] == "error" and not clean["markdown"] and not clean["blocks"]
    rows = list(reversed(stats.recent(paths.stats_db, 10)))
    assert len(rows) == 4 and [r["status"] for r in rows[1:3]] == ["cursor_expired"] * 2
