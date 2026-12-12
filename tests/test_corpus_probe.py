"""Offline checks of the private case endpoint and S5.1 expectations."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chains_corpus import BASE, CONV, MAIN, Replay

from frankenweb import chains, routes, stats
from frankenweb.core import Core, make_app
from frankenweb.corpus import CHECKS, load
from frankenweb.corpus.probe import case_route, isolated, probe
from frankenweb.corpus.score import check, failures
from frankenweb.engines.base import EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.envelope.types import (
    Cost,
    EngineRef,
    Envelope,
    Price,
    ProductFacts,
    VariantRow,
    Variants,
)
from frankenweb.paths import Paths
from frankenweb.routes import aliexpress, amazon
from frankenweb.secrets import TokenHolder

ROOT = Path(__file__).resolve().parents[1]
CORPUS = load(ROOT)
CASES = CORPUS.cases
PATH = "/v0/corpus/case"


def reader(paths: Paths, http: FakeFetcher) -> Core:
    paths.run.mkdir(exist_ok=True)
    cfg = {**BASE, "steps": {**BASE["steps"], "http": [http.id, "meter"], "paid": ["last"]}}
    return Core(
        replace(paths, defaults=ROOT),
        "gen",
        TokenHolder(),
        None,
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
    assert len(http.calls) == (2 if key == "reddit-thread-old" else 1)
    assert not paths.cache.exists()


class Permissive(chains.DenyAll):
    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        return chains.Decision(True)


def test_free_only_and_private(paths: Paths) -> None:
    key = "device-report-blocked"
    http = Replay(key)
    core = reader(paths, http)
    core.guard = Permissive()
    meter, last = FakeFetcher("meter"), FakeFetcher("last")
    core.slots.update(meter=chains.Slot(meter, "metered"), last=chains.Slot(last, "free"))
    core.recorder = stats.Recorder(paths.stats_db)
    request = {"id": key, "digest": CORPUS.digest, "generation": "gen"}
    public = TestClient(make_app(core, False))
    private = TestClient(make_app(core, True))
    stage = TestClient(Starlette(routes=[case_route(core, b"one-run")]))
    assert public.post(PATH, json=request).status_code == 404
    assert stage.post(PATH, json=request).status_code == 403
    for wrong in ({"digest": "other"}, {"generation": "old"}, {"url": "https://bad.invalid"}):
        assert private.post(PATH, json={**request, **wrong}).status_code == 400
    response = private.post(PATH, json=request)
    core.recorder.close()
    assert response.json()["failed"] == [] and response.json()["status"] == "blocked"
    assert len(http.calls) == 1 and not meter.calls and not last.calls
    rows = stats.recent(paths.stats_db, 10)
    assert len(rows) == 5 and rows[0]["client"] == "corpus"
    assert "15704063" not in json.dumps(rows)
    assert any(a["step"] == "paid" and a["outcome"] == "skipped" for a in rows[0]["engines_tried"])
    asyncio.run(core.fetch(CASES[key]["url"]))
    assert meter.calls and last.calls


def test_amazon_never_falls_back(paths: Paths) -> None:
    case = CASES["amazon-frame-only"]
    http = FakeFetcher("http", reply=EngineReply("blocked", 403, case["url"]))
    core = reader(paths, http)
    stealth = FakeBrowser("patchright-stealth")
    core.slots[stealth.id] = chains.Slot(stealth, "free")
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["stop"] == "amazon-soft-block" and not stealth.calls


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
    monkeypatch.setattr(core, "sessions", object())
    signed = CASES["aliexpress-item-a"]
    guest = CASES["aliexpress-item-a-logged-out"]
    assert (
        isolated(core, signed).sessions is core.sessions and isolated(core, guest).sessions is None
    )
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
