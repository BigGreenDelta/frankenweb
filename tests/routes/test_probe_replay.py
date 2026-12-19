"""Offline producer checks at the private corpus boundary."""

import asyncio
import json
import threading
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from routefakes import Replay
from starlette.testclient import TestClient
from test_browser_adapter import Api, Context, Response
from test_browser_adapter import engine as browser_engine
from test_corpus_probe import CASES, CORPUS, jar, reader
from test_route_aliexpress import FIX, A, Browser, Desc, marked_pdp, page, pdp_capture
from test_route_corpus import thing_browser

from frankenweb import chains, stats
from frankenweb.core import Core, make_app
from frankenweb.corpus import runner
from frankenweb.corpus.probe import probe
from frankenweb.corpus.profile import Profile
from frankenweb.engines._browser import PageBrowser
from frankenweb.engines.base import BrowserOpts, EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser, FakeDocParser, FakeFetcher
from frankenweb.engines.firecrawl_local import Answer, FirecrawlLocal
from frankenweb.engines.rapidocr import RapidOcr
from frankenweb.envelope.blocks import markdown_tables
from frankenweb.envelope.types import EngineRef, Envelope, Table
from frankenweb.paths import Paths
from frankenweb.routes import aliexpress, amazon
from frankenweb.routes.product_facts import detail_price
from frankenweb.sessions.store import OpSessionStore, refs_from


@pytest.mark.parametrize("reverse", [True, False])
def test_mixed_slider_stops_before_description(paths: Paths, reverse: bool) -> None:
    case = CASES["aliexpress-item-a-logged-out"]
    captures = [pdp_capture(A), pdp_capture(A, body=(FIX / "punish.jsonp").read_bytes())]
    if reverse:
        captures.reverse()
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, case["url"], captured=captures)
    )
    http = FakeFetcher("http")
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["stop"] == "aliexpress-slider"
    assert len(browser.calls) == 1 and not http.calls


@pytest.mark.parametrize("credits", [0, 3])
def test_description_challenge_and_spend(paths: Paths, credits: int) -> None:
    case = CASES["aliexpress-item-a-logged-out"]
    browser = Browser(page(pdp_capture(A)))
    http = FakeFetcher("http", reply=EngineReply("blocked", 403, "", credits=credits))
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert len(browser.calls) == len(http.calls) == 1
    if credits:
        assert result["failed"] == ["cost"]
    else:
        assert result["stop"] == "aliexpress-slider"


@pytest.mark.parametrize("key", ["aliexpress-item-a", "aliexpress-item-b"])
def test_signed_case_cannot_pass_as_guest(paths: Paths, key: str) -> None:
    http, browser = producers(key)
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    case = CASES[key]
    # An ordinary read still falls back. Even a page satisfying the content
    # checks cannot stand in for a signed operation.
    ordinary, _ = asyncio.run(core.fetch_envelope(case["url"]))
    assert ordinary.status == "ok" and "new-shopper" in ordinary.markdown
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["status"] == "error" and "profile" in result["failed"], result


def test_unobserved_browser_cannot_pass(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "aliexpress-item-a"
    http, browser = Desc(A), Browser(page(marked_pdp(A)))
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    core.tokens.set(b"synthetic")
    core.sessions = OpSessionStore(refs_from({}, "aliexpress=op://synthetic"), core.tokens)
    monkeypatch.setattr(core.tokens, "read", lambda _: jar("fake-login"))
    # This browser ignores the input jar but supplies plausible post-load state.
    result = asyncio.run(probe(core, CASES[key], stats.Call("crawl"), []))
    assert result["failed"] == ["profile"]


@pytest.mark.parametrize(
    "fault", ["expired", "path", "dropped", "substitute", "drift", "replaced", "changed", "lost"]
)
def test_operation_evidence(paths: Paths, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    case = CASES["aliexpress-item-a"]
    http, browser = item_browser(case["id"])
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    core.tokens.set(b"synthetic")
    core.sessions = OpSessionStore(refs_from({}, "aliexpress=op://synthetic"), core.tokens)
    state = json.loads(jar("fake-login"))
    if fault == "expired":
        state["cookies"][0]["expires"] = 1
    if fault == "path":
        state["cookies"][0]["path"] = "/other"
    monkeypatch.setattr(core.tokens, "read", lambda _: json.dumps(state).encode())

    async def load(context: Context, cookies: list[dict]) -> None:
        context.jar = [dict(c) for c in cookies]
        if fault == "dropped":
            context.jar.pop(0)
        elif fault == "substitute":
            context.jar[0]["value"] = "another"

    async def readback(context: Context, url: str | None = None) -> list[dict]:
        if url is None and fault == "lost":
            return []
        return context.jar

    monkeypatch.setattr(Context, "add_cookies", load)
    monkeypatch.setattr(Context, "cookies", readback)
    isolated = core.sessions.isolated()
    monkeypatch.setattr(core.sessions, "isolated", lambda: isolated)
    original = browser.run_page

    async def run(*args, **kwargs) -> EngineReply:
        reply = await original(*args, **kwargs)
        if fault == "drift":
            isolated.forget()
        if fault == "replaced":
            return replace(reply)
        if fault == "changed":
            reply.html += "changed"
        return reply

    monkeypatch.setattr(browser, "run_page", run)
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    if fault == "lost":
        assert "whose-prices-line" in result["failed"] and "profile" not in result["failed"]
    else:
        assert result["status"] == "error" and "profile" in result["failed"]
    assert "fake-login" not in json.dumps(result) and "another" not in json.dumps(result)
    assert len(core.tokens._on_change) == 1


@pytest.mark.parametrize("key", ["aliexpress-item-a-logged-out", "aliexpress-item-a"])
def test_unexpected_profile_entry_stops_before_navigation(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    case = CASES[key]
    http, browser = item_browser(key)
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    extra = json.loads(jar("fixture"))["cookies"][0]
    if case["session"] != "none":
        core.tokens.set(b"synthetic")
        core.sessions = OpSessionStore(refs_from({}, "aliexpress=op://synthetic"), core.tokens)
        monkeypatch.setattr(core.tokens, "read", lambda _: jar("fake-login"))
        extra["name"] = "unexpected"

    async def load(context: Context, cookies: list[dict]) -> None:
        context.jar = [*cookies, extra]

    monkeypatch.setattr(Context, "add_cookies", load)
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["status"] == "error" and "profile" in result["failed"]
    (context,) = browser._browser.contexts
    assert context.closed and extra in context.jar and not context.page.url


def test_profile_checks_requested_and_observed_urls_independently() -> None:
    url = CASES["aliexpress-item-a"]["url"]
    other = CASES["aliexpress-item-b"]["url"]
    profile = Profile("none", url)
    with pytest.raises(ValueError, match="profile unavailable"):
        profile.watch("browser", other, BrowserOpts())

    opts = profile.watch("browser", url, BrowserOpts())
    assert opts.observe
    # The same region entries apply to both items. Only the URL differs.
    cookies = aliexpress._with_region([])
    with pytest.raises(ValueError, match="unexpected browser context"):
        opts.observe(other, cookies)
    assert callable(opts.observe(url, cookies))


def test_guest_context_isolated(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    signed = CASES["aliexpress-item-a"]
    guest = CASES["aliexpress-item-a-logged-out"]
    http, browser = item_browser(signed["id"])
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    core.tokens.set(b"synthetic")
    core.sessions = OpSessionStore(refs_from({}, "aliexpress=op://synthetic"), core.tokens)
    reads = 0

    def read(ref: str) -> bytes:
        nonlocal reads
        reads += 1
        return jar("fake-login")

    monkeypatch.setattr(core.tokens, "read", read)
    for case in (signed, guest, signed):
        capture = marked_pdp(A, signed_in=case is signed)
        browser._api().plan["responses"] = [(0, Response(capture.url, body=capture.body))]
        assert not asyncio.run(probe(core, case, stats.Call("crawl"), []))["failed"]
    assert reads == 2 and len(core.tokens._on_change) == 1
    first, public, last = browser._browser.contexts
    assert first.closed and public.closed and last.closed and first is not last
    assert public.jar == aliexpress._with_region([])
    assert first.jar == last.jar and first.jar != public.jar


@pytest.mark.parametrize("mode", ["signed", "missing", "lost", "guest"])
def test_private_operation(paths: Paths, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    key = "aliexpress-item-a" + ("-logged-out" if mode == "guest" else "")
    case = CASES[key]
    http, browser = item_browser(key)
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    if mode != "missing":
        core.tokens.set(b"synthetic")
        core.sessions = OpSessionStore(refs_from({}, "aliexpress=op://synthetic"), core.tokens)
        monkeypatch.setattr(core.tokens, "read", lambda _: jar("fake-login"))
    if mode == "lost":

        async def lose(context: Context, url: str | None = None) -> list[dict]:
            return context.jar if url else []

        monkeypatch.setattr(Context, "cookies", lose)
    instance = bytes(32)
    client = TestClient(make_app(core, True, instance=instance))
    replies = []

    def fetch(body: dict) -> tuple[int, dict]:
        response = client.post(runner.CASE_PATH, json=body)
        replies.append(response.json())
        return response.status_code, response.json()

    endpoint = runner.Endpoint(fetch, instance)
    subset = replace(CORPUS, cases={key: case}, pace={"default": 0.001})
    report: dict = {"candidate": "gen", "live": "gen", "cases": []}
    runner.compare(subset, report, endpoint, endpoint, threading.Event())
    assert "proof" not in str(report)
    assert all("proof" in reply for reply in replies)
    assert all(value not in str(replies) for value in ("fake-login", "_hvn_login", "op://"))
    if mode in ("missing", "lost"):
        assert len(replies) == 1 and report["error"] == "profile"
        assert not report["complete"] and not report["ok"] and not report["parity_ok"]
        assert ("profile" in replies[0]["failed"]) == (mode == "missing")
    else:
        assert report["complete"] and report["ok"] and report["parity_ok"]
        assert len(replies) == 2 and replies[0]["proof"] != replies[1]["proof"]
        replay = runner.Endpoint(lambda _: (200, replies[0]), instance)
        with pytest.raises(ValueError, match="invalid corpus reply"):
            runner.checked(replay, "gen", CORPUS.digest, key, case["session"])


DOCUMENTS = {
    "govuk-pdf": "Motor Vehicle Block Exemption report",
    "arxiv-pdf-no-ext": "Attention Is All You Need",
    "arxiv-pdf-small": "VERY DEEP CONVOLUTIONAL NETWORKS",
    "w3c-dummy-pdf": "Dummy PDF file",
    "govuk-docx": "Risk Assessment Template",
}


def document(key: str) -> str:
    if key == "govuk-docx":
        return """# Risk Assessment Template

| | | | | | | | | |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Facility / Activity** | **Identify the hazards** | | **Who/what may be harmed** | \
**Risk likelihood** | **Severity of harm** | **Overall risk** | **Existing control measures** | \
**Recommendations/ further action required** |
"""
    if key == "w3c-dummy-pdf":
        return DOCUMENTS[key]
    return (
        "# "
        + DOCUMENTS[key]
        + "\n\n"
        + "\n\n".join(
            f"Section {n}. The following figures summarize the comparison for group {n}. "
            "The control group was measured separately."
            for n in range(200)
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "no slot",
        "wrong version",
        "wrong pin",
        "conflicting result",
        "error result",
        "cached result",
        "discovery after reader",
        "blocked discovery",
        "missing discovery",
        "conflicting tiers",
        "vpn discovery",
        "http retry",
        "skipped",
        "duplicate attempt",
        "equivalent headings",
        "wrong generation",
        "unknown winner",
        "missing attempt",
        "fallback",
        "recovery",
        "failed first",
        "late success",
        "displaced blank",
        "missing label",
        "missing cell",
        "extra cell",
        "case",
        "nonempty blank",
        "swapped",
        "markdown only",
        "blocks only",
    ],
)
def test_sealed_primary_documents(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    core = reader(paths, FakeFetcher("http"))
    engine = FakeDocParser("docling", version="2.150.1")
    if change == "wrong pin":
        engine.version = "0.0.0"
    if change != "no slot":
        core.slots[engine.id] = chains.Slot(engine, "free")
        core.generation_free |= {engine.id}
    case = CASES["govuk-docx"]
    md = document(case["id"])
    damaged = md.replace("**Severity of harm**", "")
    if change == "displaced blank":
        damaged = md.replace(" | | **Who/what may be harmed**", " | **Who/what may be harmed** | ")
    if change == "missing cell":
        damaged = md.replace("**Severity of harm** | ", "")
    if change == "extra cell":
        damaged = md.replace("**Severity of harm**", "| **Severity of harm**")
    if change == "nonempty blank":
        damaged = md.replace(" | | **Who", " | extra | **Who")
    if change == "case":
        damaged = md.replace("Overall risk", "Overall Risk")
    if change == "swapped":
        damaged = md.replace(
            "Severity of harm** | **Overall risk", "Overall risk** | **Severity of harm"
        )
    if change in {
        "displaced blank",
        "missing cell",
        "nonempty blank",
        "case",
        "swapped",
        "extra cell",
        "missing label",
        "markdown only",
        "blocks only",
    }:
        bad = ["blocks"]
        text = md if change == "blocks only" else damaged
        blocks = markdown_tables(md if change == "markdown only" else damaged)
    else:
        bad = [] if change == "none" else ["winners"]
        text, blocks = md, markdown_tables(md)
    if change == "equivalent headings":
        bad = []
        table = blocks[0]
        assert isinstance(table, Table)
        table.columns = [cell.strip("*") for cell in table.rows.pop()]
        table.rows = [[""] * 9]
    ref = EngineRef(engine.id, engine.version, core.generation, "docs")
    docs = [chains.Attempt("docs", engine.id, "ok")]
    match change:
        case "wrong version":
            ref = replace(ref, version="0.0.0")
        case "wrong generation":
            ref = replace(ref, generation="other")
        case "unknown winner":
            ref = replace(ref, id="other")
            docs[0].engine = ref.id
        case "missing attempt":
            docs.clear()
        case "skipped":
            docs[0].outcome = "skipped"
        case "duplicate attempt":
            docs.append(chains.Attempt("docs", "firecrawl-local", "ok"))
        case "fallback" | "recovery":
            ref = replace(ref, id="firecrawl-local", version="0.1.1")
            docs[0].engine = ref.id
            if change == "recovery":
                docs.insert(0, chains.Attempt("docs", engine.id, "error"))
        case "failed first":
            docs[0].outcome = "error"
        case "late success":
            docs.insert(0, chains.Attempt("docs", "other", "error"))
    env = Envelope(case["url"], case["url"], status="ok", engine=ref, markdown=text, blocks=blocks)
    attempts = [chains.Attempt("http", "scrapling-http", "document"), *docs]
    match change:
        case "discovery after reader":
            attempts.reverse()
        case "blocked discovery":
            attempts[0].outcome = "blocked"
        case "missing discovery":
            attempts.pop(0)
        case "http retry":
            bad = []
            attempts.insert(0, chains.Attempt("http", "other", "blocked"))
        case "vpn discovery":
            bad = []
            attempts[0].outcome = "blocked"
            attempts[1:1] = [
                chains.Attempt("browser", "", "skipped"),
                chains.Attempt("stealth", "", "skipped"),
                chains.Attempt("vpn", "scrapling-http", "document"),
            ]
    result = chains.ChainResult("ok", "docs", ref.id, ref.version, attempts=attempts)
    env.tiers_tried = result.tiers_tried
    if change == "conflicting tiers":
        env.tiers_tried.insert(0, "docs: error")
    if change == "cached result":
        result.from_cache = True
    if change == "error result":
        result.status = "error"
    if change == "conflicting result":
        result.engine_id = "other"
    monkeypatch.setattr(Core, "fetch_envelope", AsyncMock(return_value=(env, result)))

    def endpoint(body: dict) -> tuple[int, dict]:
        challenge = runner.Challenge(bytes(32), body)
        return 200, asyncio.run(probe(core, case, stats.Call("crawl"), attempts, challenge))

    output = runner.checked(
        runner.Endpoint(endpoint, bytes(32)), core.generation, CORPUS.digest, case["id"]
    )
    assert output["status"] == "ok" and output["failed"] == bad


class LocalDocs(FirecrawlLocal):
    """The production adapter with only its wire transport replaced."""

    observed = False

    async def _call(self, method: str, path: str, body: dict | None, timeout: float) -> Answer:
        if method == "GET":
            return Answer(200, b'{"engine":"firecrawl-local","version":"0.1.1"}')
        if method == "OPTIONS":
            return Answer(501, b'{"code":"CLOUD_ONLY"}')
        assert path == "/v2/scrape" and body
        key = next(k for k in DOCUMENTS if CASES[k]["url"] == body["url"])
        docx = key == "govuk-docx"
        meta = {
            "engine": "local-document" if docx else "local-pdf",
            "url": body["url"],
            "statusCode": 200,
            "contentType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if docx
            else "application/pdf",
        }
        data = {"metadata": meta, "markdown": document(key)}
        if key == "w3c-dummy-pdf" and self.observed:
            # 0.1.1 reports a scan despite extracting the entire short heading.
            meta["numPages"] = 1
            data.update(
                markdown="## Dummy PDF file\n", warning="1 page(s) of this PDF are scanned images"
            )
        return Answer(200, json.dumps({"success": True, "data": data}).encode())


def listing(url: str) -> EngineReply:
    entries = "".join(
        f"<entry><id>t3_abc{n}</id><title>Build log {n}</title>"
        f"<author><name>/u/reader{n}</name></author><published>2026-01-01T10:00:00Z</published>"
        f'<link href="https://www.reddit.com/r/selfhosted/comments/abc{n}/build/"/></entry>'
        for n in range(25)
    )
    feed = f'<feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'
    return EngineReply("ok", 200, url, "application/atom+xml", raw=feed.encode())


class OcrDesc(Desc):
    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        if "desc.htm" in url:
            raw = (FIX / "description-ocr.html").read_bytes()
            return EngineReply("ok", 200, url, "text/html", raw=raw)
        raw = (FIX / "description-ocr.avif").read_bytes()
        return EngineReply("ok", 200, url, "image/avif", raw=raw)


def item_browser(key: str) -> tuple[Desc, PageBrowser]:
    pid = aliexpress.item_id(CASES[key]["url"])
    assert pid
    if key == "aliexpress-description-ocr":
        body = pdp_capture(A).body.replace(A.encode(), pid.encode())
        capture = pdp_capture(pid, body=body)
        http = OcrDesc(pid)
    else:
        capture = marked_pdp(pid, signed_in=CASES[key]["session"] != "none")
        http = Desc(pid)
    api = Api({"responses": [(0, Response(capture.url, body=capture.body))]})
    return http, browser_engine(api)


def producers(key: str) -> tuple[FakeFetcher, FakeBrowser]:
    url = CASES[key]["url"]
    browser = FakeBrowser("patchright-stealth")
    if key.startswith("aliexpress-"):
        pid = aliexpress.item_id(url)
        assert pid
        return Desc(pid), Browser(page(pdp_capture(pid), final=url))
    if key == "reddit-listing":
        return FakeFetcher("http", reply=listing), browser
    if key == "arxiv-pdf-no-ext":
        reply = EngineReply("ok", 200, url, "application/pdf", raw=b"%PDF-1.5\n% synthetic")
        return FakeFetcher("http", reply=reply), browser
    replay = Replay(key)
    if key.endswith("-login-wall"):
        destination = replay.exchanges[url]["headers"]["location"]
        reply = EngineReply(
            "ok", 200, destination, "text/html", html="<h1>Sign in to continue</h1>"
        )
        return FakeFetcher("http", reply=reply), browser
    if key == "thingiverse-benchy":
        browser = thing_browser(key)
    elif key.startswith("quotes-js"):
        rendered = asyncio.run(
            Replay("quotes-static").fetch(CASES["quotes-static"]["url"], FetchOpts())
        )
        rendered.final_url = url
        browser.reply = rendered
    return replay, browser


@pytest.mark.parametrize("observed", [True, False])
def test_all_cases_through_both_producers(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, observed: bool
) -> None:
    monkeypatch.setattr(amazon, "_uniform", lambda *_: 0)
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _: False)
    seen = []
    reads = []

    def fetch(body: dict) -> tuple[int, dict]:
        key = body["id"]
        seen.append((key, body["generation"]))
        http, browser = item_browser(key) if key.startswith("aliexpress-") else producers(key)
        core = reader(paths, http)
        core.generation = body["generation"]
        docs = LocalDocs(EngineContext("firecrawl-local", "0.1.1", {"run": {"port": 1234}}))
        docs.observed = observed
        for engine in (docs, browser):
            core.slots[engine.id] = chains.Slot(engine, "free")
        ocr = RapidOcr(EngineContext("rapidocr", "1.4.4"), env={"OCR_THREADS": "2"})
        if key == "aliexpress-description-ocr":
            core.slots[ocr.id] = chains.Slot(ocr, "free")
        core.tokens.set(b"synthetic")

        def read(ref: str) -> bytes:
            reads.append(key)
            return jar("fake-login")

        monkeypatch.setattr(core.tokens, "read", read)
        core.sessions = OpSessionStore(refs_from({}, "aliexpress=op://synthetic"), core.tokens)
        challenge = runner.Challenge(body["generation"].encode().ljust(32), body)

        async def run_probe() -> dict:
            try:
                return await probe(
                    core,
                    CASES[key],
                    stats.Call("crawl"),
                    [],
                    challenge,
                    document_reader="firecrawl-local",
                )
            finally:
                await ocr.stop()

        result = asyncio.run(run_probe())
        if isinstance(http, Replay):
            assert not http.unknown, key
        return 200, result

    report: dict = {"candidate": "new", "live": "old", "cases": []}
    candidate = runner.Endpoint(fetch, b"new".ljust(32))
    live = runner.Endpoint(fetch, b"old".ljust(32))
    runner.compare(CORPUS, report, candidate, live, stop)
    assert len(CASES) == 38
    assert seen == [(k, g) for k in CASES for g in ("new", "old")], report.get("error")
    assert reads == ["aliexpress-item-a"] * 2 + ["aliexpress-item-b"] * 2
    failed = {
        r["id"]: r["candidate"]["failed"] for r in report["cases"] if r["candidate"]["failed"]
    }
    assert report["complete"] and report["ok"]
    if observed:
        short = next(row for row in report["cases"] if row["id"] == "w3c-dummy-pdf")
        for side in ("candidate", "live"):
            assert short[side]["status"] == "ok" and not short[side]["failed"]
    assert failed == {} and report["parity_ok"]


@pytest.mark.parametrize("key", DOCUMENTS)
def test_missing_document_engine_fails_assertions(paths: Paths, key: str) -> None:
    http, _ = producers(key)
    result = asyncio.run(probe(reader(paths, http), CASES[key], stats.Call("crawl"), []))
    assert {"status", "parsed-locally", "winners"} <= set(result["failed"])


def test_product_price_scope() -> None:
    price = '<p class="price_color">£8.99</p>'
    panel = f'<div class="product_main"><h1>Book</h1>{price}</div>'
    item = detail_price(f"<main>{panel}{price}</main>")
    assert item and item.price and item.price.amount == 8.99 and item.price.currency == "GBP"
    assert detail_price(panel + panel) is None
    assert detail_price(panel.replace(price, price + price)) is None
    assert detail_price(panel.replace("£", "")) is None


def test_markdown_table_scope() -> None:
    table = "Name | Notes\n---|---\nOne | first\n"
    reply = EngineReply("ok", 200, "", markdown="~~~\n" + table + "~~~\n\n" + table)
    blocks = chains.convert_blocks(reply, None)[3]
    assert blocks == [Table(columns=["Name", "Notes"], rows=[["One", "first"]])]
    reply.markdown = "~~~\n" + table + "~~~\n"
    assert not chains.convert_blocks(reply, None)[3]
    reply.markdown = document("govuk-docx")
    (table_block,) = chains.convert_blocks(reply, None)[3]
    assert isinstance(table_block, Table) and table_block.columns == [""] * 9
    assert len(table_block.rows) == 1 and len(table_block.rows[0]) == 9
    assert not table_block.rows[0][2]


@pytest.mark.parametrize(
    "suffix,raw",
    [("txt", b"text" * 10000 + b"\xff"), ("txt", b"text" * 10000 + b"\0"), ("bin", b"example")],
)
def test_no_mime_promotion(suffix: str, raw: bytes) -> None:
    reply = EngineReply(
        "ok", 200, "https://example.org/file." + suffix, "binary/octet-stream", raw=raw
    )
    assert chains._conversion_page(reply, None).content_type == "binary/octet-stream"
