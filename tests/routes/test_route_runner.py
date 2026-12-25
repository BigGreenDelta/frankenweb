"""The runner's site-route hook with a scripted route: config checks, outcomes, hand-over."""

import asyncio
import copy
import tomllib

import pytest
from routefakes import REPO, Store

from frankenweb import chains, routes
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeDocParser, FakeFetcher
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.types import LinkItem, Links
from frankenweb.routes.base import RouteResult

BASE = tomllib.loads((REPO / "chains.toml").read_text())
MAIN = MainContent(EngineContext("trafilatura", "2.3.1"))
URL = "https://site.test/item/1"
ARTICLE = (
    "<html><head><title>A</title></head><body><article>"
    + "<p>"
    + "word " * 400
    + "</p></article></body></html>"
)


class Scripted:
    name = "scripted"
    needs = frozenset({"fetcher"})

    def __init__(
        self, result: RouteResult | Exception, needs=frozenset({"fetcher"}), applies: bool = True
    ) -> None:
        self.result, self.needs, self.applies = result, needs, applies
        self.contexts: list = []

    def target(self, url: str) -> str | None:
        return "https://site.test/canonical" if self.applies else None

    async def run(self, ctx):
        self.contexts.append(ctx)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Enriching(Scripted):
    async def enrich(self, ctx, html, final_url):
        return RouteResult(
            "ok",
            markdown="## Extra",
            blocks=[Links([LinkItem("x", "https://x.test")])],
            warnings=["enriched"],
            no_cache=True,
            cache_variant="session",
        )


class OcrParser(FakeDocParser):
    caps = frozenset({"ocr"})


@pytest.fixture(autouse=True)
def scripted_known(monkeypatch):
    monkeypatch.setattr(routes, "ROUTES", {**routes.ROUTES, "scripted": Scripted})


def doc(site: dict | None = None, **steps) -> dict:
    d = copy.deepcopy(BASE)
    d["steps"].update(
        {"http": ["h"], "browser": [], "stealth": ["b"], "docs": ["ocr"], "paid": ["p"], **steps}
    )
    d["site"] = [{"match": "site.test/item/*", "route": "scripted", **(site or {})}]
    return d


def runner(route, d: dict | None = None, http=None, browser=None, sessions=None):
    http = http or FakeFetcher("h", reply=EngineReply("ok", 200, URL, "text/html", html=ARTICLE))
    browser = browser or FakeBrowser(
        "b", reply=EngineReply("ok", 200, URL, "text/html", html=ARTICLE)
    )
    ocr = OcrParser("ocr")
    paid = FakeFetcher("p", reply=EngineReply("ok", 200, URL, "text/html", html=ARTICLE))
    engines = {
        "h": chains.Slot(http, "free"),
        "b": chains.Slot(browser, "free"),
        "ocr": chains.Slot(ocr, "free"),
        "p": chains.Slot(paid, "paid"),
    }
    r = chains.Runner(
        chains.parse(d or doc()),
        engines,
        MAIN,
        env={},
        routes={"scripted": route},
        sessions=sessions,
    )
    return r, http, browser, paid


def go(r, url: str = URL, **kw):
    return asyncio.run(r.run(url, 5, opts=chains.RequestOpts(**kw)))


def test_route_config_is_checked():
    d = doc()
    d["site"][0]["route"] = "nope"
    with pytest.raises(chains.ChainError, match=r"site\[0\]\.route: unknown route"):
        chains.parse(d)
    d = doc({"route": "aliexpress-item"})
    with pytest.raises(chains.ChainError, match="browser"):
        chains.parse(d)


def test_ok_route_answers_and_gets_only_free_engines():
    route = Scripted(
        RouteResult(
            "ok",
            "h",
            title="T",
            markdown="[a](/rel)",
            blocks=[Links([])],
            final_url="https://site.test/canonical",
            cache_variant="session",
        )
    )
    store = Store()
    r, http, browser, paid = runner(route, doc({"browser": "b", "session": "shop"}), sessions=store)
    res = go(r)
    assert res.status == "ok" and res.step == "route:scripted" and res.engine_id == "h"
    assert res.tiers_tried == ["route:scripted: ok"]
    assert res.markdown == "[a](https://site.test/rel)" and res.blocks == [Links([])]
    assert res.cache_variant == "session" and http.calls == [] and paid.calls == []
    (ctx,) = route.contexts
    assert ctx.url == "https://site.test/canonical"
    assert (ctx.fetcher_id, ctx.browser_id, ctx.ocr_id) == ("h", "b", "ocr")
    assert ctx.sessions is store and ctx.session == "shop"
    assert go(r, session="other") and route.contexts[-1].session == "other"


@pytest.mark.parametrize("cost", ["paid", "metered", "free-remote"])
def test_only_local_free_engines_are_handed_to_a_route(cost: str) -> None:
    route = Scripted(RouteResult("ok", "p", markdown="x"))
    r, *_ = runner(route, doc(http=["p"]))
    r.engines["p"] = chains.Slot(r.engines["p"].engine, cost)
    res = go(r)
    assert res.tiers_tried[0] == "route:scripted: skipped (no free engine for the route)"
    assert route.contexts == []


def test_failed_route_hands_over_with_its_warnings_and_no_cache():
    route = Scripted(
        RouteResult("failed", "h", reason="no data", warnings=["route said so"], no_cache=True)
    )
    r, http, *_ = runner(route)
    res = go(r)
    assert res.tiers_tried[:2] == ["route:scripted: error (no data)", "http: ok"]
    assert res.status == "ok" and res.step == "http" and res.warnings[0] == "route said so"
    assert res.no_cache and http.calls == [URL]


@pytest.mark.parametrize("failure", ["missing", "blocked", "crash"])
def test_configured_session_vetoes_logged_out_fallback_cache(failure: str) -> None:
    route = Scripted(RuntimeError() if failure == "crash" else RouteResult("blocked"))
    r, *_ = runner(route, doc({"session": "shop"}), sessions=Store({"shop": None}))
    if failure == "missing":
        r.routes.clear()
    res = go(r)
    assert res.step == "http" and res.no_cache and res.cache_variant == ""


def test_blocked_route_skips_the_steps_it_ran():
    route = Scripted(RouteResult("blocked", "h", reason="frame", tried=frozenset({"http"})))
    r, http, browser, _ = runner(route)
    res = go(r)
    assert res.tiers_tried[:4] == [
        "route:scripted: blocked (frame)",
        "http: skipped (the site route asked already)",
        "browser: skipped (no engine plays this step)",
        "stealth: ok",
    ]
    assert http.calls == [] and browser.calls == [URL] and res.step == "stealth"


@pytest.mark.parametrize(
    ("block", "status", "outcome"), [(True, "blocked", "blocked"), (False, "error", "error")]
)
def test_final_route_stops_the_chain(block, status, outcome):
    route = Scripted(RouteResult("final", "b", reason="slider", block=block, warnings=["w"]))
    r, http, browser, paid = runner(route, doc({"browser": "b"}))
    res = go(r)
    assert res.status == status and res.tiers_tried == [f"route:scripted: {outcome} (slider)"]
    assert res.warnings == ["w", "scripted: slider"] and res.markdown == "" and res.blocks == []
    assert http.calls == browser.calls == paid.calls == []


def test_crashing_route_is_an_error_attempt_and_the_chain_runs():
    route = Scripted(KeyError("https://site.test/secret"))
    r, *_ = runner(route)
    res = go(r)
    assert res.tiers_tried[:2] == ["route:scripted: error (KeyError)", "http: ok"]
    assert "secret" not in " ".join(res.tiers_tried)


def test_route_that_does_not_apply_or_needs_a_missing_browser_is_skipped():
    r, *_ = runner(Scripted(RouteResult("ok"), applies=False))
    assert go(r).tiers_tried[0] == "route:scripted: skipped (the route does not read this page)"
    r, *_ = runner(
        Scripted(RouteResult("ok"), needs=frozenset({"browser"})), doc({"browser": "b"}, stealth=[])
    )
    route = Scripted(RouteResult("ok"), needs=frozenset({"browser"}))
    d = doc({"browser": "b"})
    r, *_ = runner(route, d)
    r.engines.pop("b")
    assert go(r).tiers_tried[0] == "route:scripted: skipped (no free engine for the route)"


def test_unloaded_route_and_document_urls():
    r, *_ = runner(Scripted(RouteResult("ok")))
    r.routes.clear()
    assert go(r).tiers_tried[0] == "route:scripted: skipped (route not loaded)"
    route = Scripted(RouteResult("ok", markdown="never"))
    r, *_ = runner(route)
    res = go(r, "https://site.test/item/report.pdf")
    assert not [a for a in res.attempts if a.step.startswith("route:")] and route.contexts == []


def test_enricher_adds_to_a_page_the_chain_found():
    route = Enriching(RouteResult("failed", "h", reason="no"))
    r, *_ = runner(route)
    res = go(r)
    assert res.no_cache and res.cache_variant == "session"
    assert res.markdown.startswith("## Extra\n") and res.warnings[-1] == "enriched"
    assert res.blocks == [Links([LinkItem("x", "https://x.test")])]


def test_partial_route_keeps_content_and_warnings() -> None:
    r, http, *_ = runner(
        Scripted(RouteResult("partial", "h", markdown="body", warnings=["missing"]))
    )
    res = go(r)
    assert (res.status, res.markdown, res.warnings) == ("partial", "body", ["missing"])
    assert not http.calls and res.attempts[0].outcome == "partial"


def test_route_timeout_records_attempt_and_hands_over(monkeypatch) -> None:
    # Only the route needs a real timeout here. Starting a cold conversion
    # process on the fallback can itself take longer than ten milliseconds.
    monkeypatch.setattr(chains.budget, "run", lambda job, seconds: job())

    class Slow(Scripted):
        async def run(self, ctx: object) -> RouteResult:
            await asyncio.sleep(1)
            return RouteResult("ok")

    r, *_ = runner(Slow(RouteResult("failed")))
    res = asyncio.run(r.run(URL, 0.01))
    assert res.tiers_tried[:2] == ["route:scripted: error (TimeoutError)", "http: ok"]


def test_blocked_route_enables_vpn() -> None:
    route = Scripted(RouteResult("blocked", "h", tried=frozenset({"http"})))
    d = doc(
        {"chain": ["http", "vpn"]},
        vpn={"engines": ["h"], "proxy": "https://proxy.test", "when": "blocked_seen"},
    )
    r, http, *_ = runner(route, d)
    assert go(r).step == "vpn"
    assert http.opts[0].proxy == "https://proxy.test"


def test_only_ocr_capable_parsers_get_images() -> None:
    route = Scripted(RouteResult("ok", "h"))
    r, *_ = runner(route)
    r.engines["ocr"] = chains.Slot(FakeDocParser("ocr"), "free")
    go(r)
    assert route.contexts[0].ocr is None


@pytest.mark.parametrize("status", ["ok", "partial"])
def test_other_routes_cannot_return_a_route_only_destination(status) -> None:
    plan = doc()
    plan["site"].append(
        {"match": "shop.test/item/*", "route": "aliexpress-item", "chain": [], "browser": "b"}
    )
    result = RouteResult(status, "h", markdown="welcome deal", final_url="https://shop.test/item/1")
    route = Scripted(result)
    r, http, *_ = runner(route, plan)
    res = go(r)
    assert res.status == "error" and res.no_cache and not res.markdown and not http.calls
    assert res.attempts[0].outcome == "error"


@pytest.mark.parametrize("case", ["status", "bytes", "utf8", "browser", "conversion", "result"])
def test_route_size_limit_never_escalates(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr(chains.budget, "MAX_BYTES", 100)
    reply = EngineReply("ok", 200, URL, html="small")
    if case in {"status", "browser"}:
        reply.status = "too_large"
    elif case == "bytes":
        reply.raw = b"x" * 101
    elif case == "utf8":
        reply.html = "é" * 51

    class Read(Scripted):
        async def run(self, ctx: routes.RouteContext) -> RouteResult:
            if case == "browser":
                await ctx.run_page(chains.BrowserOpts())
            else:
                await ctx.get(URL)
            if case == "conversion":
                assert ctx.convert
                await ctx.convert("é" * 51, URL)
            return RouteResult("failed", "h", markdown="é" * 51 if case == "result" else "")

    http = FakeFetcher("h", reply=reply)
    browser = FakeBrowser("b", reply=reply)
    r, _, _, paid = runner(Read(RouteResult("ok")), doc({"browser": "b"}), http, browser)
    guard = AsyncMock(spec=chains.Guard)
    r.guard = guard
    result = go(r)
    assert result.status == "error" and result.no_cache
    assert result.tiers_tried == ["route:scripted: error (route resource limit)"]
    assert len(http.calls) + len(browser.calls) == 1 and not paid.calls
    guard.allow.assert_not_awaited()
    guard.spent.assert_not_awaited()


@pytest.mark.parametrize(
    ("raised", "why"),
    [
        (TimeoutError(), "the route ran out of time after"),
        (RuntimeError("boom"), "the route failed (RuntimeError)"),
    ],
)
def test_a_route_only_site_says_why_the_route_gave_nothing(raised, why) -> None:
    """Not "the route did not run" when it ran and timed out or raised."""
    route = Scripted(raised)
    r, http, *_ = runner(route, doc({"chain": []}))
    res = go(r)
    assert res.status == "error" and not http.calls
    assert any(w.startswith(f"scripted: {why}") for w in res.warnings), res.warnings
    assert all("did not run" not in w for w in res.warnings)
