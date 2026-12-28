"""S2.3 in the core: cache, sessions, guard and pacing on the request path."""

import asyncio
import io
import json
import logging
import os
from dataclasses import replace
from pathlib import Path

import pytest
from public_app import authenticated
from starlette.testclient import TestClient

from frankenweb import cache as cache_mod
from frankenweb import chains, core, logs, routes, stats
from frankenweb.engines import fakes
from frankenweb.engines.base import EngineContext, EngineReply
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope import cursor, schema
from frankenweb.envelope.types import Cursor
from frankenweb.guard import Budget, BudgetGuard, Ledger
from frankenweb.secrets import TokenHolder
from frankenweb.sessions import OpSessionStore, refs_from

CANARY = "canary-session-value-5d1e8b"
PAGE = (
    "<html><head><title>Item</title></head><body><article>"
    + "".join(f"<h2>Part {i}</h2><p>{'word ' * 60}</p>" for i in range(8))
    + "</article></body></html>"
)
ITEM = "https://www.aliexpress.com/item/1.html"
STATE = {
    "cookies": [
        {"name": "xman_t", "value": CANARY, "domain": ".aliexpress.com", "path": "/"},
        {"name": "_hvn_login", "value": "13", "domain": ".aliexpress.com", "expires": -1},
        {"name": "t", "value": CANARY + "-other", "domain": ".tracker.example"},
    ]
}


def ok(url: str = ITEM, body: str = PAGE) -> EngineReply:
    return EngineReply("ok", 200, url, "text/html", html=body)


class Reader(TokenHolder):
    """The core's token holder, with op read faked: loaded, and a storage_state."""

    def __init__(self, loaded: bool = True) -> None:
        super().__init__()
        self._fake_loaded = loaded
        self.reads = 0

    @property
    def loaded(self) -> bool:
        return self._fake_loaded

    @loaded.setter
    def loaded(self, value: bool) -> None:
        self._fake_loaded = value

    def read(self, ref: str) -> bytes:
        self.reads += 1
        return json.dumps(STATE).encode()


def make_core(paths, *engines, reader: TokenHolder | None = None, site_session: str = "", **slots):
    rec = stats.Recorder(paths.stats_db)
    plan = chains.http_only([e.id for e in engines])
    if site_session:
        plan = replace(plan, sites=(chains.Site("*.aliexpress.com/*", session=site_session),))
    plan = replace(plan, cache_rules=(chains.CacheRule(1800, match=("*.aliexpress.com",)),))
    reader = reader or Reader()
    c = core.Core(
        paths=paths,
        generation="g1",
        tokens=reader,
        recorder=rec,
        fetchers=list(engines),
        main_content=MainContent(EngineContext("trafilatura", "2.4.0")),
        converter=Converter(EngineContext("html-to-markdown", "4.0.3")),
        chains=plan,
        slots={e.id: chains.Slot(e, "free") for e in engines},
    )
    c.cache = cache_mod.Cache(paths.cache, plan)
    c.sessions = OpSessionStore(
        refs_from({"aliexpress": ("op://example-vault/aliexpress/state", ())}),
        reader,
        watch=logs.REDACTOR,
    )
    return c, rec


def post(client: TestClient, **body):
    r = client.post("/v0/fetch", json={"format": "json", **body})
    assert r.status_code == 200, r.text
    return json.loads(r.json()["blocks"][0])


@pytest.mark.parametrize(
    "url, fixture, price",
    [
        ("https://www.ebay.co.uk/sch/i.html?_nkw=parts", "search", "£120.00"),
        (
            "https://www.ebay.co.uk/sch/i.html?_nkw=parts&LH_Sold=1&LH_Complete=1",
            "sold",
            "£98.00",
        ),
        ("https://www.ebay.com/itm/100000000005", "listing", "US $129.95"),
    ],
)
def test_ebay_session_cache(paths, url: str, fixture: str, price: str) -> None:
    repo = Path(__file__).resolve().parents[1]
    plan = chains.load(replace(paths, defaults=repo), use_local=False, env={})
    body = (repo / "tests" / "fixtures" / "ebay" / f"{fixture}.html").read_text()
    http = fakes.FakeFetcher("scrapling-http", reply=ok(url, body))
    browser = fakes.FakeBrowser("patchright-stealth", reply=ok(url, body.replace(price, "$55.50")))

    class EbayReader(Reader):
        def read(self, ref: str) -> bytes:
            self.reads += 1
            cookies = [
                dict(name="example", value=CANARY, domain=f".{domain}")
                for domain in ("ebay.co.uk", "ebay.com")
            ]
            return json.dumps({"cookies": cookies}).encode()

    reader = EbayReader()
    c, rec = make_core(paths, http, browser, reader=reader)
    c.chains = plan
    c.routes = routes.load()
    c.cache = cache_mod.Cache(paths.cache, plan)
    c.sessions = OpSessionStore({}, reader)
    try:
        guest, _ = asyncio.run(c.fetch(url))
        assert price in guest["markdown"] and "/web:login ebay" in " ".join(guest["warnings"])
        guest_hit, _ = asyncio.run(c.fetch(url))
        assert guest_hit["from_cache"] and "/web:login ebay" in " ".join(guest_hit["warnings"])
        c.sessions.refs.update(refs_from({"ebay": ("op://example/ebay/storage_state", ())}))
        signed, result = asyncio.run(c.fetch(url))
        assert "$55.50" in signed["markdown"] and not signed["from_cache"]
        assert result.cache_variant == "session" and result.step == "route:ebay"
        assert CANARY not in json.dumps(signed)
        assert {cookie["domain"] for cookie in browser.opts[0].cookies or []} == {
            "." + url.split("/")[2].removeprefix("www.")
        }
        signed_hit, _ = asyncio.run(c.fetch(url))
        assert signed_hit["from_cache"] and "$55.50" in signed_hit["markdown"]
        assert http.calls == [url] and browser.calls == [url] and reader.reads == 1
        browser.reply = ok(url, "<h1>Verify you are human</h1><form><input></form>")
        blocked, _ = asyncio.run(c.fetch(url, opts=chains.RequestOpts(fresh=True)))
        assert blocked["status"] == "blocked" and http.calls == [url]
    finally:
        rec.close()


def rows(paths, rec):
    rec.close()
    return list(reversed(stats.recent(paths.stats_db, 50)))


def test_a_second_call_is_served_from_the_cache(paths):
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http)
    client = TestClient(authenticated(c))
    first = post(client, url=ITEM)
    second = post(client, url=ITEM)
    assert len(http.calls) == 1
    assert first["from_cache"] is False and second["from_cache"] is True
    assert second["cached_at"] == first["cached_at"] and second["expires_at"]
    assert second["markdown"] == first["markdown"] and second["engine"]["id"] == "http"
    assert second["cost"]["credits"] == 0 and second["cost"]["class"] == "free"
    r1, r2 = rows(paths, rec)
    assert r1["cache_hit"] == 0 and r2["cache_hit"] == 1
    assert r2["cache_age_s"] is not None and r2["cache_age_s"] >= 0
    assert r2["winner"] == "http" and r2["engines_tried"] == [] and r2["credits"] == 0


def test_rendering_happens_after_the_cache(paths):
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http)
    client = TestClient(authenticated(c))
    cut = post(client, url=ITEM, max_chars=200)
    full = post(client, url=ITEM)
    rec.close()
    assert cut["truncated"] is True and full["truncated"] is False
    assert len(full["markdown"]) > len(cut["markdown"]) and full["from_cache"] is True
    assert len(http.calls) == 1


def test_fresh_bypasses_the_cache_and_stores_the_new_page(paths):
    pages = iter([PAGE, PAGE.replace("Part 0", "Fresh 0")])
    http = fakes.FakeFetcher("http", reply=lambda url: ok(url, next(pages)))
    c, rec = make_core(paths, http)
    client = TestClient(authenticated(c))
    post(client, url=ITEM)
    new = post(client, url=ITEM, fresh=True)
    again = post(client, url=ITEM)
    rec.close()
    assert len(http.calls) == 2 and new["from_cache"] is False
    assert "Fresh 0" in new["markdown"] and "Fresh 0" in again["markdown"]
    assert again["from_cache"] is True


def test_the_cache_keeps_a_page_for_its_domains_ttl_only(paths):
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http)
    now = [1_765_540_800.0]
    assert c.chains is not None
    c.cache = cache_mod.Cache(paths.cache, c.chains, clock=lambda: now[0])
    asyncio.run(c.fetch(ITEM, 5))
    now[0] += 1799
    asyncio.run(c.fetch(ITEM, 5))
    now[0] += 1
    asyncio.run(c.fetch(ITEM, 5))
    rec.close()
    assert len(http.calls) == 2


def test_blocked_pages_are_not_cached(paths):
    http = fakes.FakeFetcher("http", reply=EngineReply("blocked", 403, ITEM, "text/html"))
    c, rec = make_core(paths, http)
    asyncio.run(c.fetch(ITEM, 5))
    env, _ = asyncio.run(c.fetch(ITEM, 5))
    rec.close()
    assert len(http.calls) == 2 and env["from_cache"] is False


def test_a_site_session_sends_its_cookies_to_free_engines_only(paths):
    http = fakes.FakeFetcher("http", reply=EngineReply("blocked", 403, ITEM, "text/html"))
    paid = fakes.FakeFetcher("cloud", reply=ok())
    c, rec = make_core(paths, http, site_session="aliexpress")
    assert c.chains is not None
    c.chains.steps["paid"] = chains.Step("paid", ("cloud",))
    c.chains.chains["default"] = chains.Chain("default", ("http", "paid"), 0)
    c.slots["cloud"] = chains.Slot(paid, "paid")
    c.guard = BudgetGuard(Budget(10, 5), Ledger(paths.data / "spend.sqlite"))
    env, _res = asyncio.run(c.fetch(ITEM, 5))
    rec.close()
    jar = http.opts[0].cookies
    assert jar is not None and {x["value"] for x in jar} == {CANARY, "13"}
    assert paid.calls == [ITEM] and paid.opts[0].cookies is None
    assert env["status"] == "ok" and env["warnings"] == []
    assert CANARY not in repr(http.opts[0])


def test_cookies_never_go_to_another_host(paths):
    http = fakes.FakeFetcher("http", reply=ok("https://other.example/"))
    c, rec = make_core(paths, http)
    asyncio.run(
        c.fetch("https://other.example/", 5, None, chains.RequestOpts(session="aliexpress"))
    )
    rec.close()
    assert http.opts[0].cookies is None


def test_locked_sessions_fetch_logged_out_and_cache_apart(paths):
    http = fakes.FakeFetcher("http", reply=ok())
    reader = Reader(loaded=False)
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    env, _ = asyncio.run(c.fetch(ITEM, 5))
    assert env["warnings"] == ["session locked"] and http.opts[0].cookies is None
    assert reader.reads == 0
    hit, _ = asyncio.run(c.fetch(ITEM, 5))
    assert hit["from_cache"] is True and hit["warnings"] == ["session locked"]
    reader.loaded = True  # unlocked: the logged-out copy is not the logged-in page
    env2, _ = asyncio.run(c.fetch(ITEM, 5))
    rec.close()
    assert env2["from_cache"] is False and env2["warnings"] == []
    assert http.opts[-1].cookies is not None and len(http.calls) == 2
    stored = cache_mod.Cache(paths.cache, c.chains).get(cache_mod.make_key(ITEM))
    assert stored is not None and "session locked" not in stored.envelope["warnings"]


def test_a_logged_in_page_never_answers_a_locked_call(paths):
    reader = Reader()

    class Http(fakes.FakeFetcher):
        async def fetch(self, url, opts):
            self.calls.append(url)
            return ok(url, PAGE.replace("Part 0", "Signed in 0") if opts.cookies else PAGE)

    http = Http("http")
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    client = TestClient(authenticated(c))
    try:
        first = post(client, url=ITEM)
        assert "Signed in 0" in first["markdown"]
        reader.loaded = False
        locked = post(client, url=ITEM)
        assert "Signed in 0" not in locked["markdown"]
        assert locked["from_cache"] is False and len(http.calls) == 2
    finally:
        rec.close()
        logs.REDACTOR.clear()


def test_a_loaded_session_outside_its_domains_stores_a_public_page(paths):
    url = "https://other.example/"
    http = fakes.FakeFetcher("http", reply=ok(url))
    c, rec = make_core(paths, http)
    try:
        asyncio.run(c.fetch(url, opts=chains.RequestOpts(session="aliexpress")))
        assert http.opts[0].cookies is None
        assert c.cache is not None
        assert c.cache.get(cache_mod.make_key(url, "aliexpress")) is None
        public, _ = asyncio.run(c.fetch(url))
        assert public["from_cache"] and http.calls == [url]
    finally:
        rec.close()
        logs.REDACTOR.clear()


def test_route_cache_veto_discards_the_previous_session_sheet(paths, monkeypatch):
    c, rec = make_core(paths, fakes.FakeFetcher("http"), site_session="aliexpress")
    assert c.chains is not None and c.cache is not None
    site = replace(c.chains.sites[0], route="shop")
    c.chains = replace(c.chains, sites=(site,))
    results = iter(
        [
            chains.ChainResult("ok", markdown="Signed in", cache_variant="session"),
            chains.ChainResult("ok", markdown="Expired", no_cache=True),
            chains.ChainResult("ok", markdown="New session", cache_variant="session"),
        ]
    )

    async def route(*args):
        return next(results)

    monkeypatch.setattr(chains.Runner, "run", route)
    try:
        first, _ = asyncio.run(c.fetch(ITEM))
        assert first["markdown"] == "Signed in"
        session = asyncio.run(c.sessions.get("aliexpress"))
        key = cache_mod.make_key(ITEM, session.cache_scope, cache_variant="session")
        assert c.cache.get(key) is not None
        assert c.cache.get(cache_mod.make_key(ITEM, session.cache_scope)) is None
        hit, res = asyncio.run(c.fetch(ITEM))
        assert hit["from_cache"] and res.cache_variant == "session"
        fresh, _ = asyncio.run(c.fetch(ITEM, opts=chains.RequestOpts(fresh=True)))
        assert fresh["markdown"] == "Expired" and c.cache.size() == 0
        again, _ = asyncio.run(c.fetch(ITEM))
        assert again["markdown"] == "New session" and not again["from_cache"]
    finally:
        rec.close()
        logs.REDACTOR.clear()


def test_an_unknown_session_is_a_warning_not_an_error(paths):
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http)
    env, _ = asyncio.run(c.fetch(ITEM, 5, None, chains.RequestOpts(session="nosuch")))
    rec.close()
    assert env["status"] == "ok"
    assert env["warnings"] == ["session nosuch is not configured; fetched logged out"]


def test_an_unreadable_session_is_a_warning_and_logged_out(paths):
    class Broken(Reader):
        def read(self, ref: str) -> bytes:
            return b"{not json " + CANARY.encode()

    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, reader=Broken(), site_session="aliexpress")
    env, _ = asyncio.run(c.fetch(ITEM, 5))
    rec.close()
    assert env["warnings"] == ["session aliexpress: not a storage_state JSON"]
    assert http.opts[0].cookies is None and CANARY not in json.dumps(env)
    # Stored as what it is: a logged-out page, never under the session's key.
    assert c.chains is not None
    store = cache_mod.Cache(paths.cache, c.chains)
    assert store.get(cache_mod.make_key(ITEM)) is not None
    assert store.get(cache_mod.make_key(ITEM, "aliexpress")) is None


@pytest.mark.parametrize(
    ("body", "says"),
    [
        ({"fresh": "yes"}, "fresh"),
        ({"ocr": 1}, "ocr"),
        ({"session": 5}, "session"),
        ({"session": "../etc"}, "session"),
        ({"session": "x" * 41}, "session"),
    ],
)
def test_request_options_are_strict(paths, body, says):
    c, rec = make_core(paths, fakes.FakeFetcher("http", reply=ok()))
    client = TestClient(authenticated(c))
    r = client.post("/v0/fetch", json={"url": ITEM, "format": "json", **body})
    assert r.status_code == 422 and says in r.json()["error"]
    (row,) = rows(paths, rec)
    assert row["status"] == "bad_request"


def test_session_values_never_touch_disk_logs_or_answers(paths, tmp_path, caplog):
    """The canary cookie value goes through a full logged-in fetch over HTTP, with the
    cache, stats, the spend ledger and JSON logs on. It must be in none of them."""
    log_file = tmp_path / "core.log"
    handler = logging.FileHandler(log_file)
    handler.setFormatter(logs.JsonFormatter())
    handler.addFilter(logs.REDACTOR)
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    class Echo:
        """An engine that says the cookie back: in an error, a log line and a raise."""

        id, version = "echo", "1"

        async def start(self): ...

        async def stop(self): ...

        async def health(self):
            from frankenweb.engines.base import Health

            return Health(True)

        async def fetch(self, url, opts):
            value = opts.cookies[0]["value"] if opts.cookies else ""
            logging.getLogger("engine.echo").warning("sent cookie %s", value)
            raise RuntimeError(f"failed with cookie {value}")

    http = fakes.FakeFetcher("http", reply=ok())
    try:
        c, rec = make_core(paths, Echo(), http, site_session="aliexpress")
        c.guard = BudgetGuard(Budget(10, 5), Ledger(paths.data / "spend.sqlite"))
        client = TestClient(core.make_app(c, admin=True))
        answer = client.post("/v0/fetch", json={"url": ITEM, "format": ["markdown", "json"]})
        assert answer.status_code == 200
        again = client.post("/v0/fetch", json={"url": ITEM, "format": "json", "fresh": True})
        status = client.get("/v0/sessions")
        rec.close()
        c.cache.close()  # type: ignore[union-attr]
    finally:
        root.removeHandler(handler)
        handler.close()
    assert http.opts[0].cookies is not None  # the session really was applied
    # The test engine's own log line is the one place the value is written on purpose;
    # every record of the core and its modules must be clean.
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name != "engine.echo")
    seen = [answer.text, again.text, status.text, ours, repr(c.sessions._kept)]
    for text in seen:
        assert CANARY not in text
    found = []
    for folder in (tmp_path,):
        for dirpath, _dirs, files in os.walk(folder):
            for name in files:
                data = Path(dirpath, name).read_bytes()
                if CANARY.encode() in data:
                    found.append(name)
    assert found == []
    assert log_file.stat().st_size > 0 and "<secret>" in log_file.read_text()
    assert json.loads(status.text)["sessions"][0]["cookies"] == 2


# ---------------------------------------------------------------- the guard on every path


class Ledgered:
    """Records every guard question and every paid engine call in one sequence."""

    def __init__(self, answers: dict[str, bool]) -> None:
        self.answers = answers
        self.log: list[tuple[str, str, int]] = []
        self.open: dict[int, str] = {}

    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        yes = self.answers.get(req.engine_id, False)
        self.log.append(("allow" if yes else "deny", req.engine_id, id(req)))
        if yes:
            self.open[id(req)] = req.engine_id
        return chains.Decision(yes, "test")

    async def spent(self, req: chains.GuardRequest, credits: float | None) -> None:
        assert self.open.pop(id(req)) == req.engine_id, "spent() for a call never allowed"
        self.log.append(("spent", req.engine_id, id(req)))


def paid_engine(kind: str, eid: str, seq: list, reply: EngineReply | Exception):
    def answer(url: str) -> EngineReply:
        seq.append(("call", eid, 0))
        if isinstance(reply, Exception):
            raise reply
        return reply

    if kind == "fetcher":
        return fakes.FakeFetcher(eid, reply=answer)
    if kind == "browser":
        return fakes.FakeBrowser(eid, reply=answer)

    class Parser(fakes.FakeDocParser):
        async def parse(self, raw, mime, url, opts=None):
            seq.append(("call", eid, 0))
            if isinstance(reply, Exception):
                raise reply
            return reply

    return Parser(eid)


DOC = EngineReply("ok", 200, "https://x.test/a.pdf", "application/pdf", raw=b"%PDF-1.7 x")
BLOCK = EngineReply("blocked", 403, "https://x.test/", "text/html")


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("outcome", ["ok", "blocked", "raise"])
@pytest.mark.parametrize(
    ("step", "kind", "cost", "url"),
    [
        ("http", "fetcher", "metered", "https://x.test/"),
        ("browser", "browser", "paid", "https://x.test/"),
        ("stealth", "browser", "metered", "https://x.test/"),
        ("vpn", "fetcher", "paid", "https://x.test/"),
        ("docs", "parser", "metered", "https://x.test/a.pdf"),
        ("paid", "fetcher", "paid", "https://x.test/"),
        ("paid", "fetcher", "free", "https://x.test/"),  # any engine on the paid step
    ],
)
def test_no_paid_call_without_allow_and_one_spent_each(step, kind, cost, url, outcome, allowed):
    seq: list = []
    reply: EngineReply | Exception = {
        "ok": EngineReply(
            "ok", 200, url, "text/html", html=PAGE, markdown="# Doc\n\ntext", credits=1.5
        ),
        "blocked": BLOCK,
        "raise": RuntimeError("engine bug"),
    }[outcome]
    eng = paid_engine(kind, "p", seq, reply)
    free = fakes.FakeFetcher("free", reply=lambda u: DOC if u.endswith(".pdf") else BLOCK)
    plan = chains.http_only(["free"])
    steps = dict(plan.steps)
    steps[step] = chains.Step(step, (*steps[step].engines, "p"))
    if step == "vpn":
        steps["vpn"] = chains.Step("vpn", ("p",), "http://proxy.test:1", "blocked_seen")
    order = ("http", "browser", "stealth", "vpn", "paid")
    plan = replace(
        plan,
        steps=steps,
        chains={
            "default": chains.Chain("default", order, 0),
            "documents": chains.Chain("documents", ("docs", "paid"), 0),
        },
    )
    g = Ledgered({"p": allowed})

    class Seq:
        def __init__(self, inner):
            self.inner = inner

        async def allow(self, req):
            d = await self.inner.allow(req)
            seq.append(("allow" if d.allowed else "deny", req.engine_id, id(req)))
            return d

        async def spent(self, req, credits):
            await self.inner.spent(req, credits)
            seq.append(("spent", req.engine_id, id(req)))

    runner = chains.Runner(
        plan,
        {"free": chains.Slot(free, "free"), "p": chains.Slot(eng, cost)},
        MainContent(EngineContext("trafilatura", "2.4.0")),
        Seq(g),
    )
    asyncio.run(runner.run(url, 5))
    calls = [i for i, e in enumerate(seq) if e[0] == "call"]
    for i in calls:
        assert seq[i - 1][0] == "allow", seq  # the guard said yes right before
        assert seq[i + 1][0] == "spent", seq  # and heard the cost right after
    assert len(calls) == sum(1 for e in seq if e[0] == "spent")
    assert g.open == {}
    if not allowed:
        assert calls == []
    assert free.calls == [] or all(c for c in free.calls)  # the free engine is never guarded
    assert not any(e[1] == "free" for e in seq if e[0] in ("allow", "deny"))


def test_the_document_bytes_never_come_from_a_paid_fetcher():
    seq: list = []
    paid = paid_engine("fetcher", "p", seq, DOC)
    parser = fakes.FakeDocParser("parser")
    plan = chains.http_only(["p"])
    plan = replace(plan, steps={**plan.steps, "docs": chains.Step("docs", ("parser",))})
    g = Ledgered({"p": False})
    runner = chains.Runner(
        plan, {"p": chains.Slot(paid, "metered"), "parser": chains.Slot(parser, "free")}, None, g
    )
    res = asyncio.run(runner.run("https://x.test/a.pdf", 5))
    assert seq == [] and parser.calls == []
    assert "docs: error (no document bytes)" in res.tiers_tried


# ---------------------------------------------------------------- pacing, ocr, health


def test_pacing_covers_local_calls_and_skips_remote_ones():
    waited: list[str] = []

    class P:
        async def wait(self, url: str) -> float:
            waited.append(url)
            return 0.0

    http = fakes.FakeFetcher("http", reply=lambda u: DOC)
    parser = fakes.FakeDocParser("parser")
    remote = fakes.FakeFetcher("remote", reply=BLOCK)
    plan = chains.http_only(["remote", "http"])
    plan = replace(plan, steps={**plan.steps, "docs": chains.Step("docs", ("parser",))})
    runner = chains.Runner(
        plan,
        {
            "http": chains.Slot(http, "free"),
            "parser": chains.Slot(parser, "free"),
            "remote": chains.Slot(remote, "free-remote"),
        },
        None,
        pacer=P(),
    )
    cookies = [{"name": "s", "value": "local-only", "domain": "x.test"}]
    res = asyncio.run(
        runner.run("https://x.test/a.pdf", 5, opts=chains.RequestOpts(ocr=True), cookies=cookies)
    )
    assert res.status == "ok"
    assert remote.opts[0].cookies is None and http.opts[0].cookies == cookies
    # One wait for the bytes fetch; none for the remote engine or the parse.
    assert waited == ["https://x.test/a.pdf"] and remote.calls == ["https://x.test/a.pdf"]
    assert parser.opts[0] is not None and parser.opts[0].ocr is True


def test_the_browser_waits_for_pacing_before_running():
    browser = fakes.FakeBrowser("b", reply=ok())
    waited: list[str] = []

    class P:
        async def wait(self, url: str) -> float:
            assert not browser.calls
            waited.append(url)
            return 0.0

    plan = chains.http_only([])
    plan.steps["browser"] = chains.Step("browser", ("b",))
    plan.chains["default"] = chains.Chain("default", ("browser",), 0)
    runner = chains.Runner(plan, {"b": chains.Slot(browser, "free")}, None, pacer=P())
    asyncio.run(runner.run(ITEM))
    assert waited == browser.calls == [ITEM]


def test_ocr_off_reaches_the_parser_too():
    http = fakes.FakeFetcher("http", reply=lambda u: DOC)
    parser = fakes.FakeDocParser("parser")
    plan = chains.http_only(["http"])
    plan = replace(plan, steps={**plan.steps, "docs": chains.Step("docs", ("parser",))})
    runner = chains.Runner(
        plan, {"http": chains.Slot(http, "free"), "parser": chains.Slot(parser, "free")}, None
    )
    asyncio.run(runner.run("https://x.test/a.pdf", 7))
    assert parser.opts[0] == chains.ParseOpts(timeout_s=7, ocr=False)


def test_paid_engines_are_never_health_probed(paths):
    probed: list[str] = []

    class Probe(fakes.FakeFetcher):
        async def health(self):
            probed.append(self.id)
            return await super().health()

    free, paid, metered = Probe("free"), Probe("paid"), Probe("metered")
    c, rec = make_core(paths, free)
    c.slots.update(paid=chains.Slot(paid, "paid"), metered=chains.Slot(metered, "metered"))
    asyncio.run(c.check_health())
    rec.close()
    assert probed == ["free"]
    assert c.health["paid"]["ok"] is None and "not probed" in c.health["paid"]["detail"]


def test_log_lines_carry_the_domain_only(paths):
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logs.JsonFormatter())
    log = logging.getLogger("frankenweb.core")
    log.addHandler(handler)
    old = log.level
    log.setLevel(logging.INFO)
    try:
        c, rec = make_core(paths, fakes.FakeFetcher("http", reply=ok()))
        client = TestClient(authenticated(c))
        post(client, url=ITEM + "?token=abc123")
        client.post("/v0/fetch", json={"url": ITEM + "?token=abc123"})  # a bad request
        rec.close()
    finally:
        log.removeHandler(handler)
        log.setLevel(old)
    lines = [json.loads(x) for x in buf.getvalue().splitlines() if '"fetch"' in x]
    assert [x["status"] for x in lines] == ["ok", "bad_request"]
    assert lines[0]["domain"] == "www.aliexpress.com" and lines[0]["engine"] == "http"
    assert "abc123" not in buf.getvalue() and "/item/" not in buf.getvalue()


def test_a_hit_on_a_paid_page_costs_nothing(paths):
    """The cached envelope says what the first fetch cost; the hit costs nothing."""
    http = fakes.FakeFetcher("http", reply=EngineReply("blocked", 403, ITEM, "text/html"))
    paid = fakes.FakeFetcher(
        "cloud", reply=EngineReply("ok", 200, ITEM, "text/html", html=PAGE, credits=2.5)
    )
    c, rec = make_core(paths, http)
    assert c.chains is not None
    c.chains.steps["paid"] = chains.Step("paid", ("cloud",))
    c.chains.chains["default"] = chains.Chain("default", ("http", "paid"), 0)
    c.slots["cloud"] = chains.Slot(paid, "paid")
    c.guard = BudgetGuard(Budget(10, 5), Ledger(paths.data / "spend.sqlite"))
    client = TestClient(authenticated(c))
    first = post(client, url=ITEM)
    second = post(client, url=ITEM)
    assert first["cost"] == {"class": "paid", "wall_s": first["cost"]["wall_s"], "credits": 2.5}
    assert second["from_cache"] and second["cost"]["credits"] == 0
    assert second["cost"]["class"] == "free" and len(paid.calls) == 1
    r1, r2 = rows(paths, rec)
    assert (r1["credits"], r1["cost_class"]) == (2.5, "paid")
    assert (r2["credits"], r2["cost_class"]) == (0, "free")


# ---- review R5: a cleared token empties the session memory


def test_a_cleared_token_forgets_the_sessions_on_the_next_fetch(paths):
    reader = Reader()
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    client = TestClient(authenticated(c))
    post(client, url=ITEM)
    assert c.sessions is not None and c.sessions._kept  # control: in memory
    assert CANARY in json.dumps([sorted(v) for v in logs.REDACTOR._values.values()])
    reader.loaded = False
    post(client, url=ITEM, fresh=True)
    rec.close()
    held = json.dumps([sorted(v) for v in logs.REDACTOR._values.values()])
    logs.REDACTOR.clear()
    assert c.sessions._kept == {} and CANARY not in held


def test_the_sweep_loop_forgets_without_any_fetch(paths):
    reader = Reader()
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    client = TestClient(authenticated(c))
    post(client, url=ITEM)
    rec.close()
    assert c.sessions is not None and c.sessions._kept
    reader.loaded = False

    async def tick():
        task = asyncio.get_running_loop().create_task(c.sweep_loop(every_s=0.01))
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(tick())
    logs.REDACTOR.clear()
    assert c.sessions._kept == {}


def test_private_hits_require_the_current_readable_session(
    paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = TokenHolder()
    reader.set(b"first")
    payload = json.dumps(STATE).encode()
    monkeypatch.setattr(reader, "read", lambda ref, **_: payload)
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    assert c.sessions is not None
    now = 0.0
    c.sessions.clock = lambda: now
    client = TestClient(authenticated(c))
    try:
        post(client, url=ITEM)
        assert post(client, url=ITEM)["from_cache"]
        reader.set(None)
        assert post(client, url=ITEM)["warnings"] == ["session locked"]
        reader.set(b"next")
        monkeypatch.setattr(reader, "read", lambda ref, **_: b"invalid")
        assert post(client, url=ITEM)["warnings"]
        assert len(http.calls) == 2  # only the public page is eligible
        monkeypatch.setattr(reader, "read", lambda ref, **_: payload)
        assert post(client, url=ITEM)["from_cache"]  # still in the failed-read cooldown
        now = 300.0
        assert not post(client, url=ITEM)["from_cache"]
        reader.set(b"replacement")
        assert not post(client, url=ITEM)["from_cache"]
        ref = c.sessions.refs["aliexpress"]
        c.sessions.refs["aliexpress"] = replace(ref, ref="op://example/another/state")
        assert not post(client, url=ITEM)["from_cache"]
        reader.set(b"another token")
        monkeypatch.setattr(reader, "read", lambda ref, **_: b"invalid")
        assert post(client, url=ITEM, fresh=True)["warnings"]
        assert http.opts[-1].cookies is None
        monkeypatch.setattr(reader, "read", lambda ref, **_: payload)
        now += 300.0
        assert not post(client, url=ITEM)["from_cache"]
        assert http.opts[6].cookies
    finally:
        rec.close()
        reader.set(None)


def test_late_private_reply_cannot_overwrite_the_replacement(paths) -> None:
    reader = Reader()
    started, release = asyncio.Event(), asyncio.Event()

    class Slow(fakes.FakeFetcher):
        async def fetch(self, url, opts):
            assert opts.cookies
            self.calls.append(url)
            if len(self.calls) == 1:
                started.set()
                await release.wait()
                return ok(url, PAGE.replace("Part 0", "Old account"))
            return ok(url, PAGE.replace("Part 0", "New account"))

    http = Slow("http")
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")

    async def race() -> None:
        old = asyncio.create_task(c.fetch(ITEM))
        await asyncio.wait_for(started.wait(), 2)
        reader.set(b"replacement")
        await c.fetch(ITEM)
        release.set()
        assert (await old)[0]["cached_at"] is None
        hit, _ = await c.fetch(ITEM)
        assert hit["from_cache"] and "New account" in hit["markdown"]

    try:
        asyncio.run(race())
    finally:
        reader.set(None)
        rec.close()


def test_login_expiry_denies_a_private_cache_hit(paths, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    state = json.loads(json.dumps(STATE))
    state["cookies"][1]["expires"] = 101
    reader = Reader()
    monkeypatch.setattr(reader, "read", lambda ref, **_: json.dumps(state).encode())
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    try:
        monkeypatch.setattr(time, "time", lambda: 100)
        asyncio.run(c.fetch(ITEM))
        monkeypatch.setattr(time, "time", lambda: 101)
        env, _ = asyncio.run(c.fetch(ITEM))
        assert not env["from_cache"] and "expired" in env["warnings"][0]
        assert http.opts[0].cookies and http.opts[1].cookies is None
    finally:
        rec.close()
        reader.set(None)


@pytest.mark.parametrize("over", [0, 1], ids=["exact", "past"])
@pytest.mark.parametrize("form", ["literal", "entities", "inline", "bdi", "custom"])
def test_session_echo_is_masked_before_clipping(
    paths, monkeypatch: pytest.MonkeyPatch, over: int, form: str
) -> None:
    import html
    import sqlite3
    import zlib

    from frankenweb.envelope.blocks import TEXT_MAX
    from frankenweb.envelope.convert import TITLE_MAX

    marker = CANARY if form == "literal" else CANARY.replace("-", "&#x2d;")
    title = "T" * (TITLE_MAX + over - len(CANARY))
    label = "L" * (TEXT_MAX + over - len(CANARY))
    control = "Unrelated label " + "x" * (TEXT_MAX - len("Unrelated label "))
    tag = {"inline": "b", "bdi": "bdi", "custom": "demo-text"}.get(form)
    reflected = marker.replace("session", f"<{tag}>session</{tag}>") if tag else marker
    echo = label + reflected
    article = (
        f'<p><a href="/item?echo={marker}">{echo}</a>'
        f'<a href="/control">{control}</a></p>'
        f'<img src="/photo" alt="{label}{marker}">'
        f"<table><caption>{echo}</caption><tr><th>{echo}</th></tr>"
        f"<tr><td>{echo}</td></tr></table>"
    )
    body = PAGE.replace("Item", title + reflected).replace("</article>", article + "</article>")
    http = fakes.FakeFetcher("http", reply=ok(ITEM + "?echo=" + marker, body))
    c, rec = make_core(paths, http, site_session="aliexpress")
    # Keep every tag, including the caption and image, for the real converter.
    c.main_content = None
    client = TestClient(authenticated(c))
    seen = []
    run = chains.budget.run

    def inspect_job(job, seconds):
        page = job.args[0]
        seen.append(html.unescape(page.html + page.final_url))
        return run(job, seconds)

    monkeypatch.setattr(chains.budget, "run", inspect_job)
    outputs = []

    def read(**options):
        response = client.post(
            "/v0/fetch",
            json={
                "url": ITEM,
                "format": ["markdown", "json"],
                "fields": ["meta", "body", "blocks"],
                "max_chars": 100,
                **options,
            },
        )
        assert response.status_code == 200
        md, js = response.json()["blocks"]
        assert title + "<secret>" in md
        if options.get("max_chars", 100) is None:
            assert label + "<secret>" in md and control in md
        else:
            assert len(md.split("\n---\n\n", 1)[1]) <= 100
        outputs.extend([md, js])
        return json.loads(js)

    try:
        first = read()
        hit = read(max_chars=None)
        more = read(cursor=first["next_cursor"], fresh=True)
        with sqlite3.connect(c.cache.path) as db:
            [(blob,)] = db.execute("SELECT body FROM entries")
        stored = zlib.decompress(blob).decode()
        recorded = rows(paths, rec)
        assert first["next_cursor"] and more["markdown"] != first["markdown"]
        assert http.calls == [ITEM] and len(seen) == 1
        assert [r["cache_hit"] for r in recorded] == [0, 1, 1]
        for text in [*outputs, stored, json.dumps(recorded), *seen]:
            for fragment in (CANARY, CANARY[:-1], CANARY[:-2], CANARY[:12]):
                assert fragment not in html.unescape(text)
        for env in (first, hit, more, json.loads(stored)):
            assert env["title"] == title + "<secret>" and len(env["title"]) <= TITLE_MAX
            blocks = {block["type"]: block for block in env["blocks"]}
            links = blocks["links"]["items"]
            table = blocks["table"]
            assert links[1]["text"] == control
            for text in (
                links[0]["text"],
                blocks["images"]["items"][0]["alt"],
                table["caption"],
                table["columns"][0],
                table["rows"][0][0],
            ):
                assert text == label + "<secret>" and len(text) <= TEXT_MAX
    finally:
        rec.close()
        c.sessions.forget()


def test_mask_preserves_unrelated_markup_and_field_caps() -> None:
    from frankenweb.envelope.blocks import TEXT_MAX, generic_blocks
    from frankenweb.envelope.convert import TITLE_MAX, page_title
    from frankenweb.envelope.types import Links

    mask = logs.CookieMask(STATE["cookies"])
    plain = "Page &amp; more <b>text</b> 13, ID 123 and &lt;secret&gt;"
    assert mask.for_conversion(plain) == plain
    encoded = CANARY.replace("-", "&#45;")
    masked = mask.for_conversion(f'<img alt="&quot;&gt;&lt;img {encoded}">')
    assert masked.count("<img") == 1 and CANARY not in masked
    assert mask(masked).endswith('&lt;img <secret>">')
    long_title = "t" * (TITLE_MAX + 1)
    long_text = "x" * (TEXT_MAX + 1)
    source = f'<title>{long_title}</title><a href="/control">{long_text}</a>'
    cleaned = mask.for_conversion(source)
    assert page_title(cleaned) == long_title[:-1]
    (links,) = generic_blocks(cleaned, ITEM)
    assert isinstance(links, Links) and links.items[0].text == long_text[:-2] + "…"


def test_visible_mask_handles_nested_tags_and_bounds_its_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mask = logs.CookieMask(STATE["cookies"])
    source = (
        '<a title="one > two">left &amp; '
        + CANARY[:6]
        + '<bdi><demo-item lang="en">'
        + CANARY[6:17]
        + "</demo-item><!--join--></bdi>"
        + CANARY[17:]
        + " &lt;right&gt;</a>"
    )
    control = source.replace(CANARY[:6], "unrelated")
    assert mask.for_conversion(control) == control
    cleaned = mask(mask.for_conversion(source))
    assert cleaned == (
        '<a title="one > two">left &amp; <secret><bdi><demo-item lang="en">'
        "</demo-item><!--join--></bdi> &lt;right&gt;</a>"
    )
    monkeypatch.setattr(logs, "_TEXT_NODES_MAX", 2)
    with pytest.raises(chains.budget.LimitExceeded):
        mask.for_conversion(source)


def test_masking_cannot_bypass_the_byte_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    mask = logs.CookieMask(STATE["cookies"])
    # Original UTF-8 exceeds the limit, but the masked version would fit.
    monkeypatch.setattr(chains.budget, "MAX_BYTES", len(CANARY) + 1)
    with pytest.raises(chains.budget.LimitExceeded):
        chains._conversion_page(ok(body="é" + CANARY), mask)
    # Conversely a short, identified preference expands when masked.
    text = "_hvn_login=13"
    monkeypatch.setattr(chains.budget, "MAX_BYTES", len(text))
    with pytest.raises(chains.budget.LimitExceeded):
        chains._conversion_page(ok(body=text), mask)


@pytest.mark.parametrize("kind", ["markdown", "raw"])
def test_conversion_jobs_exclude_reflections_in_alternate_inputs(kind: str) -> None:
    from frankenweb.engines.base import Captured

    mask = logs.CookieMask(STATE["cookies"])
    url = ITEM + "?echo=" + CANARY
    text = "Example " + CANARY
    page = EngineReply(
        "ok",
        200,
        url,
        f"text/plain; echo={CANARY}",
        markdown=text if kind == "markdown" else "",
        raw=text.encode() if kind == "raw" else None,
        captured=[Captured(url, 200, "text/plain", text.encode())],
        error=CANARY,
    )
    masked = chains._conversion_page(page, mask)
    assert not masked.captured and not masked.error
    assert CANARY not in repr(masked)
    assert mask(masked.markdown or (masked.raw or b"").decode()) == "Example <secret>"


@pytest.mark.parametrize("clear", [True, False])
def test_reflections_scrubbed_before_render_and_compression(paths, clear: bool) -> None:
    import sqlite3
    import zlib

    reader = Reader()
    logs.REDACTOR.clear()
    records = io.StringIO()
    handler = logging.StreamHandler(records)
    handler.addFilter(logs.REDACTOR)
    logger = logging.getLogger("test.reflection")
    logger.addHandler(handler)

    class Echo(fakes.FakeFetcher):
        async def fetch(self, url, opts):
            value = opts.cookies[0]["value"]
            logger.warning("before %s", value)
            if clear:
                reader.set(None)
            logger.warning("after %s", value)
            return ok(url + "?echo=" + value, PAGE.replace("Item", value).replace("Part 0", value))

    c, rec = make_core(paths, Echo("echo"), reader=reader, site_session="aliexpress")
    try:
        client = TestClient(authenticated(c))
        answer = client.post("/v0/fetch", json={"url": ITEM, "format": ["markdown", "json"]})
        assert answer.status_code == 200 and CANARY not in answer.text
        env = json.loads(answer.json()["blocks"][1])
        for field in ("title", "markdown", "final_url"):
            assert "<secret>" in env[field]
        assert records.getvalue().splitlines() == ["before <secret>", "after <secret>"]
        if clear:
            assert logs.REDACTOR.scrub(CANARY) == CANARY
        else:
            with sqlite3.connect(c.cache.path) as db:
                [(body,)] = db.execute("SELECT body FROM entries")
            stored = zlib.decompress(body)
            assert CANARY.encode() not in stored and b"<secret>" in stored
            assert CANARY not in json.dumps(post(client, url=ITEM))
    finally:
        rec.close()
        logger.removeHandler(handler)
        reader.set(None)


def test_op_details_are_private_on_read_failure(paths, monkeypatch: pytest.MonkeyPatch) -> None:
    from frankenweb.secrets import OpError

    def fail(ref: str) -> bytes:
        raise OpError(CANARY)

    reader = Reader()
    monkeypatch.setattr(reader, "read", fail)
    c, rec = make_core(
        paths, fakes.FakeFetcher("http", reply=ok()), reader=reader, site_session="aliexpress"
    )
    client = TestClient(core.make_app(c, admin=True))
    assert post(client, url=ITEM)["warnings"] == [
        "session aliexpress: the 1Password Connect read failed"
    ]
    assert CANARY not in client.get("/v0/sessions").text
    rec.close()


@pytest.mark.parametrize("winner", ["paid", "free", "none", "raises", "conversion"])
def test_charges_across_attempts_and_failed_calls(paths, winner: str) -> None:
    metered = fakes.FakeFetcher("first", reply=replace(BLOCK, credits=2.5))
    last = fakes.FakeFetcher("last", reply=replace(ok(), credits=1.5 if winner != "free" else 0))
    if winner == "raises":
        last = fakes.FakeFetcher("last", reply=RuntimeError("unknown cost"))
    c, rec = make_core(paths, metered, *([] if winner == "none" else [last]))
    c.slots["first"].cost = "metered"
    if winner not in ("none", "free"):
        c.slots["last"].cost = "paid"
    if winner == "conversion":
        from test_core import Exploding

        c.main_content = Exploding()
    ledger = Ledger(paths.data / "spend.sqlite")
    c.guard = BudgetGuard(Budget(20, 5), ledger, clock=lambda: 0)
    client = TestClient(authenticated(c))
    amount = {"none": 2.5, "free": 2.5, "paid": 4, "conversion": 4, "raises": 7.5}[winner]
    cost = "metered" if winner in ("none", "free") else "paid"
    if winner == "conversion":
        assert client.post("/v0/fetch", json={"url": ITEM, "format": "json"}).status_code == 500
    else:
        env = post(client, url=ITEM)
        assert (env["cost"]["credits"], env["cost"]["class"]) == (amount, cost)
    if winner in ("paid", "free"):
        hit = post(client, url=ITEM)
        assert hit["from_cache"] and hit["cost"]["credits"] == 0
    assert ledger.total("1970-01-01") == amount
    first, *rest = rows(paths, rec)
    assert (first["credits"], first["cost_class"]) == (amount, cost)
    assert [(r["credits"], r["cost_class"]) for r in rest] == (
        [(0, "free")] if winner in ("paid", "free") else []
    )


def test_route_fallback_reuse_veto_and_signed_in_recovery(
    paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frankenweb.envelope.types import Table, VariantRow, Variants

    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, site_session="aliexpress")
    c.chains = replace(c.chains, sites=(replace(c.chains.sites[0], route="shop"),))
    client = TestClient(authenticated(c))
    try:
        post(client, url=ITEM)
        # A missing configured route falls back without the session and vetoes reuse.
        assert not post(client, url=ITEM)["from_cache"] and len(http.calls) == 2
        assert all(opts.cookies is None for opts in http.opts)
        assert c.cache.size() == 0
        replies = iter(
            [
                chains.ChainResult("ok", markdown="reusable fallback"),
                chains.ChainResult(
                    "ok",
                    markdown="sheet",
                    blocks=[
                        Table(rows=[[CANARY]]),
                        Variants(rows=[VariantRow(options={CANARY: CANARY})]),
                    ],
                    cache_variant="session",
                ),
                chains.ChainResult("ok", markdown="stale", no_cache=True),
                chains.ChainResult("ok", markdown="recovered", cache_variant="session"),
            ]
        )

        async def route(*args) -> chains.ChainResult:
            return next(replies)

        monkeypatch.setattr(chains.Runner, "run", route)
        assert post(client, url=ITEM)["markdown"] == "reusable fallback"
        assert post(client, url=ITEM)["from_cache"]
        assert post(client, url=ITEM, fresh=True)["markdown"] == "sheet"
        hit = post(client, url=ITEM)
        assert hit["from_cache"] and hit["markdown"] == "sheet"
        assert hit["blocks"][0]["rows"] == [["<secret>"]]
        assert hit["blocks"][1]["rows"][0]["options"] == {"<secret>": "<secret>"}
        assert post(client, url=ITEM, fresh=True)["markdown"] == "stale"
        assert c.cache.size() == 0
        assert post(client, url=ITEM)["markdown"] == "recovered"
    finally:
        rec.close()
        logs.REDACTOR.clear()


@pytest.mark.parametrize("kind", ["raw", "document", "adapter", "converted", "metered"])
def test_core_stops_on_size_limits_and_records_only_actual_spend(
    paths, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    url = ITEM + ".pdf" if kind == "document" else ITEM
    reply = EngineReply("too_large", 200, url)
    if kind in {"raw", "document"}:
        monkeypatch.setattr(chains.budget, "MAX_BYTES", 8)
        reply = replace(DOC, final_url=url)
    elif kind == "converted":
        reply = ok()

        def limit(*args: object) -> None:
            raise chains.budget.LimitExceeded

        monkeypatch.setattr(chains.budget, "run", limit)
    elif kind == "metered":
        reply = replace(reply, credits=2.5)
    http = fakes.FakeFetcher("http", reply=reply)
    parser, paid = fakes.FakeDocParser("parser"), fakes.FakeFetcher("cloud", reply=ok())
    c, rec = make_core(paths, http)
    guard = Ledgered({"http": True, "parser": True, "cloud": True})
    c.guard = guard
    assert c.chains is not None
    c.chains.steps["docs"] = chains.Step("docs", ("parser",))
    c.chains.steps["paid"] = chains.Step("paid", ("cloud",))
    c.chains.chains["default"] = chains.Chain("default", ("http", "paid"), 0)
    c.slots["parser"] = chains.Slot(parser, "metered")
    c.slots["cloud"] = chains.Slot(paid, "paid")
    if kind == "metered":
        c.slots["http"].cost = "metered"
    result = post(TestClient(authenticated(c)), url=url)
    assert http.calls == [url] and not parser.calls and not paid.calls and not guard.open
    assert result["status"] == "error" and len(result["tiers_tried"]) == 1
    assert "limit" in result["warnings"][0] and not result["next_cursor"] and not c.cache.size()
    (row,) = rows(paths, rec)
    (attempt,) = row["engines_tried"]
    assert attempt["engine"] == "http" and attempt["outcome"] == "error"
    assert row["credits"] == result["cost"]["credits"] == (2.5 if kind == "metered" else 0)
    assert [(action, eid) for action, eid, _ in guard.log] == (
        [("allow", "http"), ("spent", "http")] if kind == "metered" else []
    )


def test_cached_sections_rejoin_across_formats_and_ttl_grace(paths) -> None:
    import jsonschema

    http = fakes.FakeFetcher("http", reply=ok(body=PAGE.replace("Part 3", f"Part 3 {CANARY}")))
    c, rec = make_core(paths, http, site_session="aliexpress")
    now = [1_800_000_000.0]
    c.cache.clock = lambda: now[0]
    client = TestClient(authenticated(c))
    request = {"url": ITEM, "sections": ["Part 3"], "max_chars": 97}
    first = post(client, **request)
    assert first["next_cursor"] and not first["from_cache"]
    whole = post(client, url=ITEM, sections=["Part 3"])
    assert whole["from_cache"] and "<secret>" in whole["markdown"]
    assert "Part 4" not in whole["markdown"]
    pointer = first["next_cursor"]
    ref = cursor.decode(pointer).entry
    hit = c.cache.entry(ref, first["cached_at"])
    assert CANARY not in json.dumps(hit.envelope)
    assert "Part 4" in hit.envelope["markdown"] and not hit.envelope["truncated"]
    validator = jsonschema.Draft202012Validator(schema.envelope_schema())
    validator.validate(hit.envelope)
    parts = [first["markdown"]]
    now[0] += 1800
    assert c.cache.get(hit.key) is None
    while pointer:
        assert len(parts) < 10
        response = client.post(
            "/v0/fetch",
            json={**request, "format": ["markdown", "json"], "cursor": pointer, "fresh": True},
        )
        assert response.status_code == 200 and CANARY not in response.text
        md, js = response.json()["blocks"]
        page = json.loads(js)
        validator.validate(page)
        assert page["from_cache"] and not page["cost"]["credits"]
        assert md.split("\n---\n\n", 1)[1] == page["markdown"]
        parts.append(page["markdown"])
        pointer = page["next_cursor"]
        if pointer:
            assert cursor.decode(pointer).entry == ref
    assert "".join(parts) == whole["markdown"]
    now[0] += cache_mod.CURSOR_GRACE_S
    for fresh in (False, True):
        response = client.post(
            "/v0/fetch",
            json={**request, "format": "json", "cursor": first["next_cursor"], "fresh": fresh},
        )
        assert response.status_code == 410
    assert http.calls == [ITEM]
    recorded = rows(paths, rec)
    assert [r["status"] for r in recorded] == ["ok"] * (len(parts) + 1) + ["cursor_expired"] * 2
    assert all(r["cache_hit"] and not r["engines_tried"] for r in recorded[1:-2])
    assert CANARY not in json.dumps(recorded)
    c.sessions.forget()


def test_old_page_expires_after_eviction_and_same_second_replacement(paths) -> None:
    http = fakes.FakeFetcher("http", reply=ok)
    c, rec = make_core(paths, http)
    now = [1_800_000_000.0]
    c.cache.clock = lambda: now[0]
    client = TestClient(authenticated(c))
    first = post(client, url=ITEM, max_chars=60)
    old = cursor.decode(first["next_cursor"])
    c.cache.max_bytes = c.cache.size() * 3 // 2
    now[0] += 0.1
    other = ITEM + "?other"
    post(client, url=other)
    assert c.cache.get(cache_mod.make_key(ITEM)) is None
    assert c.cache.get(cache_mod.make_key(other)) is not None
    c.cache.close()
    assert c.chains is not None
    c.cache = cache_mod.Cache(paths.cache, c.chains, clock=lambda: now[0])
    http.reply = ok(body=PAGE.replace("word", "fresh"))
    new = post(client, url=ITEM, max_chars=60)
    latest = cursor.decode(new["next_cursor"])
    assert old.cached_at == latest.cached_at and old.entry != latest.entry
    for fresh in (False, True):
        response = client.post(
            "/v0/fetch",
            json={"url": ITEM, "format": "json", "cursor": first["next_cursor"], "fresh": fresh},
        )
        assert response.status_code == 410 and "fresh fresh" not in response.text
    suffix = post(client, url=ITEM, cursor=new["next_cursor"], fresh=True)
    assert suffix["from_cache"] and "fresh fresh" in suffix["markdown"]
    assert http.calls == [ITEM, other, ITEM]
    assert [r["status"] for r in rows(paths, rec)] == ["ok"] * 3 + ["cursor_expired"] * 2 + ["ok"]


def test_cursor_bound_to_different_sections_or_past_end_is_bad_input(paths) -> None:
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http)
    client = TestClient(authenticated(c))
    first = post(client, url=ITEM, max_chars=80)
    pointer = cursor.decode(first["next_cursor"])
    past = cursor.encode(replace(pointer, offset=first["chars_total"] + 1))
    for fresh in (False, True):
        for changes in ({"cursor": first["next_cursor"], "sections": ["Part 1"]}, {"cursor": past}):
            response = client.post(
                "/v0/fetch", json={"url": ITEM, "format": "json", "fresh": fresh, **changes}
            )
            assert response.status_code == 422
    assert http.calls == [ITEM]
    assert [r["status"] for r in rows(paths, rec)] == ["ok"] + ["bad_request"] * 4


def test_token_change_during_cursor_read_invalidates_the_hit(
    paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Reader()
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    client = TestClient(authenticated(c))
    first = post(client, url=ITEM, max_chars=50)
    pointer = cursor.decode(first["next_cursor"])
    entry = c.cache.entry

    def rotate(ref: str, cached_at: str) -> cache_mod.Hit:
        assert (ref, cached_at) == (pointer.entry, pointer.cached_at)
        hit = entry(ref, cached_at)
        reader.set(b"replacement")
        return hit

    monkeypatch.setattr(c.cache, "entry", rotate)
    response = client.post(
        "/v0/fetch", json={"url": ITEM, "format": "json", "cursor": first["next_cursor"]}
    )
    reader.set(None)
    assert response.status_code == 410 and "Part 4" not in response.text
    assert http.calls == [ITEM]
    assert [r["status"] for r in rows(paths, rec)] == ["ok", "cursor_expired"]


def test_paging_is_bound_to_the_request_and_version(paths, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = Reader()
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http, reader=reader)
    c.sessions.refs.update(refs_from({"other": ("op://example/test/state", ("aliexpress.com",))}))
    client = TestClient(authenticated(c))
    request = {"url": ITEM, "session": "aliexpress", "format": "json", "wait_ms": 1}
    first = post(client, **request, max_chars=100)
    original = cursor.decode(first["next_cursor"])
    assert len(original.entry) == 81 and original.offset == first["chars"]
    pointer = first["next_cursor"]
    expected = ["ok"]

    def page(status: int, **changes) -> None:
        data = {**request, "cursor": pointer, "fresh": True, **changes}
        response = client.post("/v0/fetch", json=data)
        assert response.status_code == status
        expected.append({410: "cursor_expired", 422: "bad_request", 200: "ok"}[status])
        if status == 200:
            assert json.loads(response.json()["blocks"][0])["from_cache"]

    page(200)
    page(422, cursor="malformed")
    page(422, cursor=None)
    with monkeypatch.context() as m:
        m.setattr(c.cache, "entry", lambda *_: pytest.fail("foreign cache lookup"))
        page(410, session="other")
        page(410, session="")
        page(410, ocr=True)
        page(410, url=ITEM + "?other")
        page(410, wait_ms=2)
        page(410, wait_for="#other")
        m.setattr(c.sessions, "current", lambda *_: False)
        page(410)
    assert http.calls == [ITEM] and reader.reads == 2
    new = post(client, **request, fresh=True, max_chars=100)
    expected.append("ok")
    assert cursor.decode(new["next_cursor"]).entry != original.entry
    page(410, fresh=False)
    page(410)
    pointer = new["next_cursor"]
    page(200)
    reader.set(b"replacement")
    page(410)
    assert len(http.calls) == 2
    recorded = rows(paths, rec)
    assert [r["status"] for r in recorded] == expected
    assert sum(r["cache_hit"] for r in recorded) == 2
    reader.set(None)


@pytest.mark.parametrize(
    "damage",
    ["schema", "body", "missing", "nested", "eviction", "route", "prices", "sku", "amount"],
)
def test_cursor_does_not_refetch_bad_or_ineligible_entries(paths, damage: str) -> None:
    http = fakes.FakeFetcher("http", reply=ok())
    c, rec = make_core(paths, http)
    key = cache_mod.make_key(ITEM, cache_variant="session" if damage == "route" else "")
    env, _ = asyncio.run(c.fetch(ITEM))
    if damage == "schema":
        env["schema_version"] = 2
    if damage == "missing":
        del env["engine"]
    if damage == "nested":
        del env["engine"]["version"]
    if damage in {"prices", "sku", "amount"}:
        from dataclasses import asdict

        from frankenweb.envelope.types import Price, VariantRow, Variants

        row = VariantRow(price=Price(3.5, "USD"), sku="001")
        block = asdict(Variants(prices="Listed", rows=[row]))
        env["blocks"] = [block]
        if damage == "prices":
            del block["prices"]
        elif damage == "sku":
            del block["rows"][0]["sku"]
        else:
            block["rows"][0]["price"]["amount"] = True
    hit = c.cache.put(key, env)
    if damage == "body":
        with c.cache._conn as db:
            db.execute("UPDATE entries SET body = ?", (b"broken",))
    if damage == "eviction":
        c.cache.discard(key)
    pointer = Cursor(hit.ref, hit.cached_at, 1)
    encoded = cursor.encode(pointer)
    client = TestClient(authenticated(c))
    for fresh in (True, False):
        response = client.post(
            "/v0/fetch", json={"url": ITEM, "format": "json", "cursor": encoded, "fresh": fresh}
        )
        assert response.status_code == 410
    assert http.calls == [ITEM]
    assert [r["status"] for r in rows(paths, rec)] == ["cursor_expired"] * 2


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("op whoami failed: invalid account", "Connect check failed"),
        ("setup failed", "Connect check failed"),
    ],
)
def test_admin_probe_classifies_failure_without_echoing_stderr(
    paths, monkeypatch: pytest.MonkeyPatch, diagnostic: str, expected: str
) -> None:
    from frankenweb.secrets import OpError

    def fail() -> dict:
        raise OpError(f"{diagnostic} {CANARY}")

    reader = Reader()
    monkeypatch.setattr(reader, "whoami", fail)
    c, rec = make_core(paths, reader=reader)
    answer = TestClient(core.make_app(c, admin=True)).get("/v0/secrets")
    rec.close()
    assert answer.json()["error"] == expected and CANARY not in answer.text


def test_complete_short_page_records_one_charge_and_one_attempt(paths) -> None:
    reply = EngineReply(
        "ok", 200, ITEM, "text/plain", html="The office opens at nine on weekdays.", credits=1.5
    )
    http = fakes.FakeFetcher("http", reply=reply)
    c, rec = make_core(paths, http)
    c.slots["http"].cost = "metered"
    c.guard = BudgetGuard(Budget(10, 5), Ledger(paths.data / "spend.sqlite"))
    client = TestClient(authenticated(c))
    first = post(client, url=ITEM)
    assert first["status"] == "ok" and "short page" in first["warnings"][0]
    assert len(first["tiers_tried"]) == 1 and first["cost"]["credits"] == 1.5
    assert post(client, url=ITEM)["from_cache"]
    charged, hit = rows(paths, rec)
    assert len(charged["engines_tried"]) == 1 and charged["credits"] == 1.5
    assert hit["credits"] == 0 and hit["engines_tried"] == []


def test_cancelled_paid_fetch_records_settlement_and_propagates(paths) -> None:
    import httpx

    running = asyncio.Event()

    class Waiting(fakes.FakeFetcher):
        async def fetch(self, url, opts):
            running.set()
            await asyncio.Event().wait()
            pytest.fail("unexpected completion")

    http = Waiting("paid")
    c, rec = make_core(paths, http)
    c.slots["paid"].cost = "paid"
    ledger = Ledger(paths.data / "spend.sqlite")
    c.guard = BudgetGuard(Budget(10, 5), ledger, clock=lambda: 0)

    async def cancel() -> None:
        transport = httpx.ASGITransport(app=authenticated(c))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            task = asyncio.create_task(
                client.post("/v0/fetch", json={"url": ITEM, "format": "json"})
            )
            await asyncio.wait_for(running.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(cancel())
    [row] = rows(paths, rec)
    assert row["credits"] == ledger.total("1970-01-01") == 5
    assert ledger.outstanding("1970-01-01") == 0
    assert row["status"] == "cancelled" and row["cost_class"] == "paid"
    [attempt] = row["engines_tried"]
    assert attempt["engine"] == "paid" and attempt["outcome"] == "error"


def test_short_preferences_only_redact_identified_fields(
    paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from urllib.parse import quote, quote_plus

    from frankenweb.envelope.types import VariantRow, Variants

    value = CANARY + "/a + b"
    state = {
        "cookies": [
            *STATE["cookies"],
            {"name": "pref", "value": "1", "domain": ".aliexpress.com"},
            {"name": "secret", "value": value, "domain": ".aliexpress.com"},
        ]
    }
    reader = Reader()
    monkeypatch.setattr(reader, "read", lambda ref, **_: json.dumps(state).encode())
    c, rec = make_core(paths, reader=reader, site_session="aliexpress")
    calls = []

    async def echo(*args) -> chains.ChainResult:
        calls.append(1)
        assert (
            logs.REDACTOR.scrub("Part 1, pref=1 and ID 123") == "Part 1, pref=<secret> and ID 123"
        )
        assert logs.REDACTOR.scrub(quote_plus(value)) == "<secret>"
        return chains.ChainResult(
            "ok",
            title="Item 1",
            final_url=ITEM + "?size=1&pref=1",
            markdown=(
                '## Part 1\nID 123 and pref=12, "pref": "1"\n'
                f"{quote(value, safe='')} {quote_plus(value)}"
            ),
            blocks=[
                Variants(rows=[VariantRow(options={"option1": "1", "option13": "13", "pref": "1"})])
            ],
        )

    monkeypatch.setattr(chains.Runner, "run", echo)
    client = TestClient(authenticated(c))
    try:
        for hit in (False, True):
            env = post(client, url=ITEM)
            assert env["from_cache"] is hit and env["url"] == ITEM and env["title"] == "Item 1"
            assert env["final_url"] == ITEM + "?size=1&pref=<secret>"
            assert (
                env["markdown"]
                == '## Part 1\nID 123 and pref=12, "pref": "<secret>"\n<secret> <secret>'
            )
            assert env["blocks"][0]["rows"][0]["options"] == {
                "option1": "1",
                "option13": "13",
                "pref": "<secret>",
            }
        assert calls == [1]
    finally:
        rec.close()
        reader.set(None)


@pytest.mark.parametrize("marker", ["q3w5z", "q3w5z678"])
def test_cookie_records_on_loopback(paths, monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
    import html
    import sqlite3
    import threading
    import zlib
    from http.cookies import SimpleCookie
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from frankenweb.engines.scrapling import HttpEngine

    received: list[bool] = []
    filtered: list[str] = []
    unrelated = '{"name":"size","value":"1"}'
    controls = f"Part 1, ID 123, {unrelated}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
            received.append("sid" in jar and jar["sid"].value == marker)
            value = jar["sid"].value
            records = [
                {"name": "sid", "value": value},
                {"value": value, "path": "/", "name": "sid"},
                {"name": "pref", "value": "1"},
            ]
            data = json.dumps(records)
            content = f"sid={value} {data} {controls}"
            record = logging.makeLogRecord({"msg": content})
            logs.REDACTOR.filter(record)
            filtered.append(record.getMessage())
            body = PAGE.replace("Part 0", html.escape(content)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    host = "127.0.0.1"
    state = {
        "cookies": [
            {"name": "sid", "value": marker, "domain": host},
            {"name": "pref", "value": "1", "domain": host},
        ]
    }
    reader = Reader()
    monkeypatch.setattr(reader, "read", lambda ref, **_: json.dumps(state).encode())
    c, rec = make_core(paths, HttpEngine(EngineContext("http", "0")), reader=reader)
    c.sessions.refs.update(refs_from({"demo": ("op://example/demo/state", (host,))}))
    c.cache._conn.close()
    c.cache._conn = sqlite3.connect(":memory:", check_same_thread=False)
    c.cache._conn.executescript(cache_mod.SCHEMA)
    listener = ThreadingHTTPServer((host, 0), Handler)
    threading.Thread(target=listener.serve_forever, args=(0.02,), daemon=True).start()
    try:
        url = f"http://{host}:{listener.server_port}/item/123"
        client = TestClient(authenticated(c))
        first, hit = (post(client, url=url, session="demo") for _ in range(2))
        assert received == [True] and not first["from_cache"] and hit["from_cache"]
        [(body,)] = c.cache._conn.execute("SELECT body FROM entries")
        stored = zlib.decompress(body)
        assert marker.encode() not in stored
        assert len(filtered) == 1
        for text in (
            first["markdown"],
            hit["markdown"],
            json.loads(stored)["markdown"],
            filtered[0],
        ):
            assert marker not in text and "sid=<secret>" in text
            assert text.count('"value": "<secret>"') == 3
            assert controls in text
        assert first["url"] == hit["url"] == url
    finally:
        listener.shutdown()
        listener.server_close()
        c.cache.close()
        rec.close()
        reader.set(None)


def test_cookie_record_boundaries_and_nested_fields() -> None:
    mask = logs.CookieMask([{"name": "pref", "value": "1"}])
    record = {"value": "1", "path": "/}", "meta": {"name": "size", "value": "1"}, "name": "pref"}
    expected = dict(record, value="<secret>")
    assert core._clean_block([record], mask) == [expected]
    assert mask(json.dumps(record)) == json.dumps(expected)
    assert mask(str(record)) == str(expected)
    assert mask(json.dumps(json.dumps(record))) == json.dumps(json.dumps(expected))
    assert mask(r'{"value":"\u0031","name":"pref"}') == '{"value":"<secret>","name":"pref"}'
    controls = '[{"name":"pref","value":"12"},{"name":"size","value":"1"},{"value":"1"}]'
    assert mask(controls) == controls
    longer = logs.CookieMask([{"name": "sid", "value": "123456"}])
    assert longer(r'{"value":"\u003123456","name":"sid"}') == '{"value":"<secret>","name":"sid"}'


def test_an_unknown_inventory_is_a_warning_not_a_silent_logged_out_fetch(paths) -> None:
    """Discovery is on but the session list could not be read through Connect: the
    request says so instead of fetching as if no session were saved."""
    import httpx

    http = fakes.FakeFetcher("http", reply=ok())
    reader = TokenHolder({"FW_OP_CONNECT_HOST": "https://connect.example"})
    reader.set(b"connect-token")
    reader.connect_transport = httpx.MockTransport(lambda r: httpx.Response(503))
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    c.sessions = OpSessionStore({}, reader, discover=True)
    assert asyncio.run(c.sessions.refresh()) == {
        "status": "unavailable",
        "reason": "Connect answered HTTP 503 for vaults",
    }
    env, _res = asyncio.run(c.fetch(ITEM, 5))
    rec.close()
    assert env["warnings"] == [
        "AliExpress session unknown: the session list could not be read"
        " (Connect answered HTTP 503 for vaults); retrying"
    ]
    status = {i["site"]: i["status"] for i in c.sessions.status()}
    assert status["aliexpress"] == "unknown"


def test_a_request_rereads_the_inventory_once_connect_is_back(paths) -> None:
    """No manual refresh: a request for an automatic site while the list is unknown
    reads it again (at most once a minute) and then uses the saved login."""
    import httpx

    up = False
    lists = 0

    def connect(request: httpx.Request) -> httpx.Response:
        nonlocal lists
        if not up:
            return httpx.Response(503)
        if request.url.path == "/v1/vaults":
            return httpx.Response(200, json=[{"id": "vaultid", "name": "web-sessions"}])
        lists += 1
        item = {"id": "itemid", "title": "AliExpress session", "vault": {"id": "vaultid"}}
        return httpx.Response(200, json=[item])

    http = fakes.FakeFetcher("http", reply=ok())
    reader = TokenHolder({"FW_OP_CONNECT_HOST": "https://connect.example"})
    reader.set(b"connect-token")
    reader.connect_transport = httpx.MockTransport(connect)
    reads: list[str] = []

    def read(ref: str) -> bytes:
        reads.append(ref)
        cookie = {"name": "xman_t", "value": "v", "domain": ".aliexpress.com", "path": "/"}
        login = {"name": "_hvn_login", "value": "13", "domain": ".aliexpress.com", "path": "/"}
        return json.dumps({"cookies": [cookie, login]}).encode()

    reader.read = read
    now = 0.0
    c, rec = make_core(paths, http, reader=reader, site_session="aliexpress")
    c.sessions = OpSessionStore({}, reader, clock=lambda: now, discover=True)
    assert asyncio.run(c.sessions.refresh())["status"] == "unavailable"
    up = True
    env, _res = asyncio.run(c.fetch(ITEM, 5))  # inside the cooldown: no read yet
    assert lists == 0 and "session unknown" in env["warnings"][0]
    now = 61.0
    env, _res = asyncio.run(c.fetch(ITEM, 5, opts=chains.RequestOpts(fresh=True)))
    rec.close()
    assert lists == 1
    assert reads == ["op://vaultid/itemid/storage_state"]
    assert not any("session unknown" in w for w in env["warnings"])
    status = {i["site"]: i["status"] for i in c.sessions.status()}
    assert status["aliexpress"] == "loaded"


@pytest.mark.parametrize("host", ["uk.farnell.com", "cpc.farnell.com"])
def test_element14_bypasses_page_cache(paths, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    monkeypatch.setenv("FW_ELEMENT14_REF", "test-reference")

    class ShopReader(Reader):
        def read(self, ref: str) -> bytes:
            self.reads += 1
            return CANARY.encode()

    reader = ShopReader()
    data = {"numberOfResults": 1, "products": [{"sku": "123", "displayName": "Fuse"}]}
    body = json.dumps({"keywordSearchReturn": data}).encode()
    http = fakes.FakeFetcher("scrapling-http", reply=EngineReply("ok", 200, "", raw=body))
    c, rec = make_core(paths, http, reader=reader)
    repo = Path(__file__).resolve().parents[1]
    c.chains = chains.load(replace(paths, defaults=repo), use_local=False, env={})
    c.routes = routes.load(reader)
    monkeypatch.setattr(c.cache, "get", lambda key: pytest.fail("unexpected cache lookup"))
    try:
        for _ in range(2):
            page, result = asyncio.run(c.fetch(f"https://{host}/search?st=fuse"))
            assert result.step == "route:element14" and result.no_cache
            assert "Fuse" in page["markdown"] and not page["from_cache"]
            assert CANARY not in json.dumps(page) and CANARY not in repr(result)
            assert not result.cache_ref and not c.cache.size()
        assert len(http.calls) == 2 and reader.reads == 1
    finally:
        rec.close()
