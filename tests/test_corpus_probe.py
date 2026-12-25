"""Offline checks of the private case endpoint and S5.1 expectations."""

import asyncio
import json
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chains_corpus import BASE, CONV, MAIN, Replay

from frankenweb import chains, logs, routes, stats
from frankenweb.core import Core, make_app
from frankenweb.corpus import CHECKS, load
from frankenweb.corpus.probe import UnsafeCost, case_route, isolated, probe
from frankenweb.corpus.score import check, failures
from frankenweb.engines.base import EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.envelope.types import (
    Cost,
    EngineRef,
    Envelope,
    ImageItem,
    Images,
    Price,
    ProductFacts,
    VariantRow,
    Variants,
)
from frankenweb.mcp.access import AccessKey, verifier
from frankenweb.paths import Paths
from frankenweb.routes import aliexpress, amazon
from frankenweb.secrets import TokenHolder
from frankenweb.sessions.store import OpSessionStore, refs_from

ROOT = Path(__file__).resolve().parents[1]
CORPUS = load(ROOT)
CASES = CORPUS.cases
PATH = "/v0/corpus/case"


def reader(paths: Paths, http: FakeFetcher) -> Core:
    paths.run.mkdir(exist_ok=True)
    http.id = "scrapling-http"
    cfg = {
        **BASE,
        "steps": {**BASE["steps"], "http": [http.id, "playwright-page"], "paid": ["rapidocr"]},
    }
    return Core(
        replace(paths, defaults=ROOT),
        "gen",
        TokenHolder(),
        None,
        generation_free=frozenset(
            (
                http.id,
                MAIN.id,
                CONV.id,
                "patchright-stealth",
                "firecrawl-local",
                "playwright-page",
                "rapidocr",
            )
        ),
        main_content=MAIN,
        converter=CONV,
        routes=routes.load(),
        chains=chains.parse(cfg),
        slots={e.id: chains.Slot(e, "free") for e in (http, MAIN, CONV)},
    )


@pytest.mark.parametrize(
    "key",
    [
        "example-domain",
        "quotes-static",
        "hn-front",
        "wikipedia-raw",
        "python-docs-asyncio-task",
        "python-docs-stdtypes",
        "rfc9110-text",
        "reddit-thread-old",
        "python-docs-404",
    ],
)
def test_fixture(paths: Paths, key: str) -> None:
    http = Replay(key)
    core = reader(paths, http)
    result = asyncio.run(probe(core, CASES[key], stats.Call("crawl"), []))
    assert result["failed"] == []
    assert len(http.calls) == (3 if key == "reddit-thread-old" else 1)
    assert not paths.cache.exists()


def test_recorded_example_title_stays_out_of_the_body(paths: Paths) -> None:
    """The real pipeline keeps the recorded <title> out of the scored body."""
    case = CASES["example-domain"]
    title_only = {**case, "expect": {**case["expect"], "must_contain": ["Example Domain"]}}
    core = reader(paths, Replay("example-domain"))
    result = asyncio.run(probe(core, title_only, stats.Call("crawl"), []))
    assert result["status"] == "ok" and result["failed"] == ["must_contain"]


class Permissive(chains.DenyAll):
    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        return chains.Decision(True)


def test_free_only_and_private(paths: Paths) -> None:
    key = "device-report-blocked"
    http = Replay(key)
    core = reader(paths, http)
    core.guard = Permissive()
    meter, last = FakeFetcher("playwright-page"), FakeFetcher("rapidocr")
    core.slots[meter.id] = chains.Slot(meter, "metered")
    core.slots[last.id] = chains.Slot(last, "free")
    view = isolated(core, CASES[key])
    assert meter.id not in view.slots and last.id in view.slots
    core.recorder = stats.Recorder(paths.stats_db)
    request = {"id": key, "digest": CORPUS.digest, "generation": "gen", "nonce": "a" * 64}
    public = TestClient(make_app(core, False, bearer=AccessKey(verifier(b"synthetic"))))
    private = TestClient(make_app(core, True, instance=bytes(32)))
    stage = TestClient(Starlette(routes=[case_route(core, b"one-run")]))
    assert public.post(PATH, json=request).status_code == 401
    auth = {"Authorization": "Bearer synthetic"}
    assert public.post(PATH, json=request, headers=auth).status_code == 404
    assert private.get("/health").json() == {"ok": True, "generation": "gen"}
    assert private.post("/mcp").status_code == 404
    assert stage.get("/health").status_code == 404
    assert stage.post("/mcp").status_code == 404
    assert stage.post(PATH, json=request).status_code == 403
    for wrong in (
        {"digest": "other"},
        {"generation": "old"},
        {"nonce": "A" * 64},
        {"id": "unrecognized-case"},
        {"url": "https://bad.invalid"},
    ):
        assert private.post(PATH, json={**request, **wrong}).status_code == 400
    response = private.post(PATH, json=request)
    core.recorder.close()
    assert response.json()["failed"] == [] and response.json()["status"] == "blocked"
    assert len(http.calls) == 1 and not meter.calls and not last.calls
    rows = stats.recent(paths.stats_db, 10)
    assert len(rows) == 7 and rows[0]["client"] == "corpus"
    assert rows[0]["corpus_request_id"] == sha256(request["nonce"].encode("ascii")).hexdigest()
    assert all(row["corpus_request_id"] is None for row in rows[1:])
    assert all(
        value not in json.dumps(rows)
        for value in (request["nonce"], "bad.invalid", "unrecognized-case")
    )
    assert "15704063" not in json.dumps(rows)
    assert any(a["step"] == "paid" and a["outcome"] == "skipped" for a in rows[0]["engines_tried"])
    asyncio.run(core.fetch(CASES[key]["url"]))
    assert meter.calls and last.calls


def test_overlapping_case_requests_have_distinct_stats_ids(paths: Paths) -> None:
    first, second = "python-docs-asyncio-task", "python-docs-stdtypes"
    domain = "docs.python.org"

    async def run() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        replays = {CASES[key]["url"]: Replay(key) for key in (first, second)}

        class PausedReplay(FakeFetcher):
            async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
                if url == CASES[first]["url"] and not entered.is_set():
                    entered.set()
                    await release.wait()
                return await replays[url].fetch(url, opts)

        core = reader(paths, PausedReplay("http"))
        recorder = core.recorder = stats.Recorder(paths.stats_db)
        app = make_app(core, True, instance=bytes(32))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def submit(case: str, nonce: str) -> None:
                response = await client.post(
                    PATH,
                    json={"id": case, "digest": CORPUS.digest, "generation": "gen", "nonce": nonce},
                )
                assert response.status_code == 200
                result = response.json()
                assert result["id"] == case and result["failed"] == []
                assert "corpus_request_id" not in result

            try:
                async with asyncio.timeout(15), asyncio.TaskGroup() as requests:
                    slow = requests.create_task(submit(first, "a" * 64))
                    await entered.wait()
                    await submit(second, "b" * 64)
                    assert not slow.done()
                    release.set()
                ordinary = await client.post(
                    "/v0/fetch",
                    json={"url": CASES[first]["url"], "format": "json"},
                    headers={"x-fw-client": "corpus"},
                )
                assert ordinary.status_code == 200
            finally:
                recorder.close()

    asyncio.run(run())
    with closing(stats.connect(paths.stats_db)) as conn:
        rows = conn.execute(
            "SELECT id, client, generation, domain, corpus_request_id FROM calls ORDER BY id"
        ).fetchall()
        dump = "\n".join(conn.iterdump())
    fast_id = sha256(b"b" * 64).hexdigest()
    slow_id = sha256(b"a" * 64).hexdigest()
    assert [(client, gen, host, request_id) for _, client, gen, host, request_id in rows[:2]] == [
        ("corpus", "gen", domain, fast_id),
        ("corpus", "gen", domain, slow_id),
    ]
    assert len(rows) == len({row[0] for row in rows}) == 3
    assert rows[2][1:] == ("corpus", "gen", domain, None)
    for value in ("a" * 64, "b" * 64, CASES[first]["url"], CASES[second]["url"]):
        assert value not in dump


def test_change_during_fetch_stops_before_helpers(paths: Paths) -> None:
    def change(url: str) -> EngineReply:
        (paths.local / "engines.local.toml").write_text(
            '[engines.patchright-stealth]\ncost = "metered"\n'
        )
        return EngineReply("failed", 500, url)

    http = FakeFetcher("http", reply=change)
    core = reader(paths, http)
    fallback = FakeBrowser("patchright-stealth")
    core.slots[fallback.id] = chains.Slot(fallback, "free")
    result = asyncio.run(probe(core, CASES["device-report-blocked"], stats.Call("crawl"), []))
    assert len(http.calls) == 1 and not fallback.calls and result["failed"] == ["cost"]


def test_policy_change_rejects_successful_reply_without_fallback(paths: Paths) -> None:
    def change(url: str) -> EngineReply:
        (paths.local / "engines.local.toml").write_text(
            '[engines.scrapling-http]\ncost = "metered"\n'
        )
        return EngineReply("ok", 200, url, "text/plain", raw=b"fixture")

    http = FakeFetcher("http", reply=change)
    case = CASES["example-domain"]
    view = isolated(reader(paths, http), case)
    # No second call can catch the change on its way in.
    with pytest.raises(UnsafeCost) as denied:
        asyncio.run(view.slots[http.id].engine.fetch(case["url"], FetchOpts()))
    assert http.calls == [case["url"]]
    assert denied.value.engine == http.id and denied.value.credits == 0


def test_amazon_never_falls_back(paths: Paths) -> None:
    case = CASES["amazon-frame-only"]
    http = FakeFetcher("http", reply=EngineReply("blocked", 403, case["url"]))
    core = reader(paths, http)
    stealth = FakeBrowser("patchright-stealth")
    core.slots[stealth.id] = chains.Slot(stealth, "free")
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["stop"] == "amazon-soft-block" and not stealth.calls


@pytest.mark.parametrize("redirect", ["/errors/validateCaptcha", "/interstitial"])
def test_amazon_challenge_redirect(paths: Paths, redirect: str) -> None:
    case = CASES["amazon-frame-only"]
    reply = EngineReply(
        "ok",
        200,
        "https://www.amazon.co.uk" + redirect,
        html="Click the button below to continue shopping",
    )
    http = FakeFetcher("http", reply=reply)
    core = reader(paths, http)
    fallback = FakeBrowser("patchright-stealth")
    core.slots[fallback.id] = chains.Slot(fallback, "free")
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["stop"] == "amazon-soft-block" and len(http.calls) == 1 and not fallback.calls


def test_amazon_price_block(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "amazon-variants-2d"

    class Blocked(Replay):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            if amazon.SLOT_PATH in url:
                self.calls.append(url)
                return EngineReply("blocked", 429, url)
            return await super().fetch(url, opts)

    http = Blocked(key)
    monkeypatch.setattr(amazon, "_uniform", lambda *_: 0)
    result = asyncio.run(probe(reader(paths, http), CASES[key], stats.Call("crawl"), []))
    assert result["stop"] == "amazon-soft-block" and len(http.calls) == 2


def test_slider(paths: Paths) -> None:
    case = CASES["aliexpress-item-a-logged-out"]
    http = FakeFetcher("http")
    core = reader(paths, http)
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, case["url"] + "/" + aliexpress.PUNISH)
    )
    core.slots[browser.id] = chains.Slot(browser, "free")
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["stop"] == "aliexpress-slider" and len(browser.calls) == 1 and not http.calls


def test_sessions_and_prices(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    core = reader(paths, FakeFetcher("http"))
    signed = CASES["aliexpress-item-a"]
    guest = CASES["aliexpress-item-a-logged-out"]
    assert isolated(core, guest).sessions is None
    assert CHECKS == {s["name"] for c in CASES.values() for s in c["expect"].get("checks", [])}
    price = Price(1, "GBP")
    rows = [VariantRow({}, price=price, sku=str(n)) for n in range(2)]
    env = Envelope(
        "",
        "",
        status="ok",
        engine=EngineRef("e", "v", "gen", "route:aliexpress-item"),
        markdown=aliexpress.session_line(aliexpress.LOGGED_IN)
        + "\n| SKU |\n|---|\n| 0 |\n| 1 |\n"
        + "GBP " * 500,
        blocks=[Variants(rows=rows)],
    )
    assert not failures(signed, env, [], None)
    assert failures(guest, env, [], None) == ["whose-prices-line"]
    rows[0].price = None
    assert failures(signed, env, [], None) == ["blocks"]
    env.markdown = aliexpress.session_line(aliexpress.NO_SESSION)
    assert check(env, guest["expect"]["checks"][0], None)


def test_description_image_check_requires_ocr_text() -> None:
    case = CASES["aliexpress-description-ocr"]
    image = ImageItem("https://img.test/a.jpg", "description image 1", "")
    env = Envelope(
        "",
        "",
        status="ok",
        engine=EngineRef("e", "v", "gen", "route:aliexpress-item"),
        markdown="OCR: 1 of 1 description images",
        blocks=[Images([image])],
    )
    assert failures(case, env, [], None) == ["description-image-ocr"]
    with_text = replace(env, blocks=[Images([replace(image, ocr="Size chart")])])
    assert not failures(case, with_text, [], None)


@pytest.mark.parametrize("record", ["metered", "paid", "free-remote", None, "free"])
@pytest.mark.parametrize("staging", [True, False])
def test_both_cost_sources(
    paths: Paths, make_gen, monkeypatch: pytest.MonkeyPatch, record: str | None, staging: bool
) -> None:
    from test_core import CHAINS_TOML

    from frankenweb.engines import scrapling

    http = FakeFetcher("http")
    monkeypatch.setattr(scrapling, "HttpEngine", lambda _: http)
    (paths.defaults / "chains.toml").write_text(
        CHAINS_TOML.replace('main_content = "trafilatura"', "")
    )
    spec = {
        "entry": "frankenweb.engines.scrapling:HttpEngine",
        "run_mode": "inproc",
        "resolved": "x==1",
    }
    if record:
        spec["cost"] = record
    make_gen("gen", {"genid": "gen", "engines": {"http": spec}, "groups": {}})
    core = Core.load(paths, "gen", TokenHolder(), None, staging=staging)
    core.guard = Permissive()
    try:
        case = CASES["device-report-blocked"]
        assert ("http" in core.slots) == (not staging or record == "free")
        assert ("http" in isolated(core, case).slots) == (record == "free")
        if record == "free":
            (paths.local / "engines.local.toml").write_text(
                'schema = 1\n[engines.http]\ncost = "paid"\n'
            )
        asyncio.run(probe(core, case, stats.Call("crawl"), []))
        assert not http.calls
    finally:
        if core.cache:
            core.cache.close()


@pytest.mark.parametrize("key", ["device-report-blocked", "amazon-frame-only"])
def test_credits_abort_even_on_failed_reply(paths: Paths, key: str) -> None:
    http = FakeFetcher("http", reply=EngineReply("failed", 500, "", credits=2))
    core = reader(paths, http)
    fallback = FakeBrowser("patchright-stealth")
    core.slots[fallback.id] = chains.Slot(fallback, "free")
    attempts: list[chains.Attempt] = []
    result = asyncio.run(probe(core, CASES[key], stats.Call("crawl"), attempts))
    assert result["failed"] == ["cost"] and chains.total_cost(attempts) == ("paid", 2)
    assert len(http.calls) == 1 and not fallback.calls
    core.generation_free -= {MAIN.id}
    with pytest.raises(ValueError, match="conversion"):
        isolated(core, CASES[key])


def jar(value: str) -> bytes:
    return json.dumps(
        {
            "cookies": [
                {"name": "_hvn_login", "value": value, "domain": ".aliexpress.com", "path": "/"}
            ]
        }
    ).encode()


@pytest.mark.parametrize("fail", [True, False])
def test_probe_preserves_live_session(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    core = reader(paths, FakeFetcher("http"))
    watch = logs.Redactor()
    core.tokens.set(b"synthetic")
    refs = refs_from({}, "aliexpress=op://synthetic")
    store = core.sessions = OpSessionStore(refs, core.tokens, watch=watch)
    values = iter([jar("live-marker"), b"invalid" if fail else jar("probe-marker")])
    monkeypatch.setattr(core.tokens, "read", lambda _, **__: next(values))
    live = asyncio.run(store.get("aliexpress"))
    assert live and store.current(live)

    masks = []

    def check_masks(url: str) -> EngineReply:
        masks.append((watch.scrub("live-marker"), watch.scrub("probe-marker")))
        return EngineReply("failed", 500, url)

    from types import SimpleNamespace

    async def cookies() -> list:
        return []

    browser = FakeBrowser(
        "patchright-stealth",
        reply=check_masks,
        page=SimpleNamespace(context=SimpleNamespace(cookies=cookies)),
    )
    core.slots[browser.id] = chains.Slot(browser, "free")
    asyncio.run(probe(core, CASES["aliexpress-item-a"], stats.Call("crawl"), []))
    assert masks == ([] if fail else [("<secret>", "<secret>")])
    assert store.current(live) and asyncio.run(store.get("aliexpress")) is live
    assert "live-marker" not in watch.scrub("live-marker")
    assert watch.scrub("probe-marker") == "probe-marker"
    assert len(core.tokens._on_change) == 1


@pytest.mark.parametrize("replacement", [None, b"rotated"])
def test_probe_cancels_on_token_change(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, replacement: bytes | None
) -> None:
    core = reader(paths, FakeFetcher("http"))
    core.tokens.set(b"synthetic")
    core.sessions = OpSessionStore(refs_from({}, "aliexpress=op://synthetic"), core.tokens)
    monkeypatch.setattr(core.tokens, "read", lambda _, **__: jar("probe-marker"))

    async def run() -> None:
        started = asyncio.Event()

        async def stalled(*args, **kwargs) -> None:
            started.set()
            await asyncio.Event().wait()

        browser = FakeBrowser("patchright-stealth")
        monkeypatch.setattr(browser, "run_page", stalled)
        core.slots[browser.id] = chains.Slot(browser, "free")
        task = asyncio.create_task(probe(core, CASES["aliexpress-item-a"], stats.Call("crawl"), []))
        await asyncio.wait_for(started.wait(), 2)
        core.tokens.set(replacement)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert len(core.tokens._on_change) == 1

    asyncio.run(run())


def test_required_text_is_in_body_only() -> None:
    case = CASES["example-domain"]
    (phrase,) = case["expect"]["must_contain"]
    env = Envelope("", "", title=phrase, status="ok", engine=EngineRef("e", "v", "gen", "http"))
    assert failures(case, env, [], None) == ["must_contain"]
    env.markdown = phrase
    env.title = "excluded"
    exp = {**case["expect"], "must_not_contain": ["excluded", "other"]}
    assert failures({**case, "expect": exp}, env, [], None) == []
    env.markdown += " other"
    assert failures({**case, "expect": exp}, env, [], None) == ["must_not_contain[1]"]


@pytest.mark.parametrize(
    ("title", "body", "failed"),
    [
        # The recorded reply: the site's name only in <title>, the phrase in the body.
        (
            "Example Domain",
            "This domain is for use in documentation examples without needing permission.",
            [],
        ),
        ("Example Domain", "", ["must_contain"]),
        ("Example Domain", "# Example Domain\n\nMore information...", ["must_contain"]),
        ("This domain is for use in documentation examples", "Example Domain", ["must_contain"]),
        ("", "this domain is for use in documentation examples", ["must_contain"]),
        ("", "This domain is for use in illustrative examples in documents.", ["must_contain"]),
    ],
)
def test_example_domain_reads_the_body(title: str, body: str, failed: list[str]) -> None:
    env = Envelope(
        "https://example.com/",
        "https://example.com/",
        title=title,
        markdown=body,
        status="ok",
        engine=EngineRef("e", "v", "gen", "http"),
    )
    assert failures(CASES["example-domain"], env, [], None) == failed


# The first lines firecrawl-local 0.1.1 returns for the recorded arXiv PDF.
# pdftotext and Docling also give the small-caps title in upper case.
ARXIV_HEAD = (
    "Published as a conference paper at ICLR 2015\n\n"
    "## VERY DEEP CONVOLUTIONAL NETWORKS\n\n### FOR LARGE-SCALE IMAGE RECOGNITION\n\n"
)
ARXIV_ABSTRACT = "very deep convolutional networks (up to 19 weight layers)"


@pytest.mark.parametrize(
    ("title", "body", "passes"),
    [
        ("", ARXIV_HEAD, True),
        ("", ARXIV_HEAD.replace("VERY DEEP CONVOLUTIONAL", "Very Deep Convolutional"), False),
        ("", ARXIV_HEAD.replace("CONVOLUTIONAL", "RECURRENT"), False),
        ("", ARXIV_ABSTRACT, False),
        ("VERY DEEP CONVOLUTIONAL NETWORKS", "", False),
        ("", "", False),
    ],
)
def test_arxiv_small_caps_title(title: str, body: str, passes: bool) -> None:
    filler = "\n\n".join(f"Section {n}. The networks were evaluated." for n in range(600))
    env = Envelope(
        "https://arxiv.org/pdf/1409.1556",
        "https://arxiv.org/pdf/1409.1556",
        title=title,
        markdown=f"{body}{filler}\n",
        status="ok",
        content_type="application/pdf",
        engine=EngineRef("firecrawl-local", "0.1.1", "gen", "docs"),
    )
    assert len(env.markdown) >= 20000
    expected = [] if passes else ["must_contain"]
    assert failures(CASES["arxiv-pdf-small"], env, [], None) == expected


def test_red_checks() -> None:
    case = CASES["amazon-frame-only"]
    env = Envelope(
        "", "", status="partial", cost=Cost("paid", 121, 1), blocks=[ProductFacts(Price(2, "EUR"))]
    )
    assert set(failures(case, env, [], None)) == {
        "status",
        "min_chars",
        "must_contain",
        "winners",
        "cost",
        "max_wall_s",
        "blocks",
        "not-page-frame",
    }
    for name in CHECKS - {"sections", "whose-prices-line", "no-zip-bytes"}:
        assert not check(env, {"name": name}, None), name
