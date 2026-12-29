"""Real Core, session store and cache with synthetic readers and fixture-only engines."""

import asyncio
import json
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from urllib.parse import urljoin

import pytest
import test_route_aliexpress as ali
import test_route_amazon as uk
import test_route_amazon_search as uk_search
from public_app import authenticated
from starlette.testclient import TestClient

from frankenweb import cache, chains, core, routes, stats
from frankenweb.engines.base import Captured, Cookies, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.envelope import budget
from frankenweb.envelope.types import Cursor
from frankenweb.pacing import Pacer
from frankenweb.paths import Paths
from frankenweb.secrets import SessionLocked, TokenHolder
from frankenweb.sessions import OpSessionStore, Session, refs_from


class Reader(TokenHolder):
    def __init__(self, jar: Cookies) -> None:
        super().__init__()
        self.jar = jar
        self.available = True
        self.fail = False
        self.reads = 0

    @property
    def loaded(self) -> bool:
        return self.available

    def read(self, ref: str) -> bytes:
        self.reads += 1
        if self.fail:
            raise SessionLocked
        return json.dumps({"cookies": self.jar}).encode()


class Pace(Pacer):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    async def wait(self, url: str) -> float:
        self.calls.append(url)
        return await super().wait(url)


@contextmanager
def combined(
    paths: Paths, runner: chains.Runner, reader: Reader
) -> Generator[tuple[core.Core, cache.Cache, OpSessionStore, Pace]]:
    refs = refs_from(
        {
            "amazon": ("op://example/amazon/state", ()),
            "uk-shop": ("op://example/uk-shop/state", ("amazon.co.uk",)),
            "aliexpress": ("op://example/aliexpress/state", ()),
            "shop": ("op://example/shop/state", ("aliexpress.com",)),
        }
    )
    store = OpSessionStore(refs, reader, discover=True)
    entries = cache.Cache(paths.cache, runner.chains)
    pacer = Pace()
    recorder = stats.Recorder(paths.stats_db)
    app = core.Core(
        paths,
        "fixture",
        reader,
        recorder,
        main_content=runner.main,
        chains=runner.chains,
        slots=runner.engines,
        routes=routes.load(),
        sessions=store,
        cache=entries,
        pacer=pacer,
    )
    try:
        yield app, entries, store, pacer
    finally:
        recorder.close()
        entries.close()


GREETING = uk.PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<")


@pytest.mark.parametrize("search", [False, True])
def test_amazon_signed_in_offer_and_location(paths: Paths, search: bool) -> None:
    page_url = uk_search.URL if search else uk.URL_1D
    # Keep the captured public markup and add dummy session-only fields in memory.
    html = (uk_search.FIXTURES / "lunyee-3018.html").read_text() if search else GREETING
    if search:
        html = html.replace(
            "Arrives before Christmas",
            'Details <span class="a-icon-prime"></span>Order within 3 hrs',
            1,
        ).replace("£1,599.00", "£1,499.00")
    else:
        primary_delivery = (
            '<div class="a-spacing-base" '
            'id="mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_LARGE">'
        )
        html = html.replace(
            primary_delivery,
            primary_delivery + '<span class="a-icon-prime"></span>'
            "<p>Deliver to Fictionville ZZ0 0ZZ</p>"
            "<p>Delivering to <span>Fictionville ZZ0 0ZZ</span> - <a>Update location</a></p>"
            "<a>Update location</a>"
            "<span>FREE delivery Saturday Details Order within 3 hrs</span>",
            1,
        )
    html = (
        '<div id="nav-link-accountList">Hello, ACCOUNT-MARKER'
        '<span id="nav-link-accountList-nav-line-1">Hello, ACCOUNT-MARKER</span></div>'
        '<div id="contextualIngressPt">Deliver to ACCOUNT-MARKER LOCATION-MARKER</div>' + html
    )

    class Page(uk.Page):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            if search and url == page_url:
                self.calls.append(url)
                self.opts.append(opts)
                return EngineReply("ok", 200, url, "text/html", html=html)
            return await super().fetch(url, opts)

    reader = Reader(
        [
            uk.COOKIES[0],
            uk.COOKIES[1],
            dict(uk.COOKIES[0], name="session-id"),
            dict(uk.COOKIES[0], name="_abck"),
            dict(uk.COOKIES[0], name="x-acbuk", domain="www.amazon.co.uk"),
        ]
    )
    http = Page(html)
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), reader) as (app, _, store, _):
        env, result = asyncio.run(app.fetch(page_url))
        assert result.cache_variant == "session" and result.status == "ok"
        assert http.calls[0] == page_url and not browser.calls
        assert not http.opts[0].follow_redirects
        assert [c["name"] for c in http.opts[0].cookies or []] == [
            "at-acbuk",
            "session-id",
            "x-acbuk",
        ]
        session = asyncio.run(store.get("amazon"))
        assert session is not None
        for host in ("www.amazon.com", "evilamazon.co.uk", "amazon.co.uk.example"):
            assert store.cookies_for(session, f"https://{host}/s?k=test") is None
        output = json.dumps(env)
        assert "ACCOUNT-MARKER" not in output and "LOCATION-MARKER" not in output
        assert "Deliver to " not in output
        assert "Delivering to " not in output and "Update location" not in output
        assert "Fictionville" not in output and "ZZ0 0ZZ" not in output
        if search:
            table = env["blocks"][1]
            row = table["rows"][0]
            assert row[table["columns"].index("Price")] == "£1,499.00"
            assert row[table["columns"].index("Prime")] == "Yes"
            assert "Order within 3 hrs" in row[table["columns"].index("Delivery")]
        else:
            facts = env["blocks"][0]
            assert facts["price"]["amount"] == 17.19
            assert "FREE delivery Saturday Order within 3 hrs" == facts["delivery"]
            assert facts["prices"] == "your own, logged in with your Amazon session."


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize(
    ("status", "html", "redirect", "auth_rejected"),
    [
        (200, "<title>Robot Check</title><p>PRIVATE-MARKER</p>", "", False),
        (200, '<form name="signIn"><p>PRIVATE-MARKER</p></form>', "", True),
        (302, "", "/ap/signin?openid.return_to=PRIVATE-MARKER", True),
    ],
)
def test_amazon_signed_in_barrier_stops(
    paths: Paths, search: bool, status: int, html: str, redirect: str, auth_rejected: bool
) -> None:
    url = uk_search.URL if search else uk.URL_1D

    class Barrier(uk.Page):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            self.calls.append(url)
            self.opts.append(opts)
            return EngineReply("ok", status, url, html=html, redirect_to=redirect)

    http = Barrier()
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, entries, store, _):
        env, result = asyncio.run(app.fetch(url))
        assert result.status == "blocked" and result.no_cache
        assert (uk.amazon.SESSION_BLOCKED in json.dumps(env)) == auth_rejected
        amazon = next(item for item in store.status() if item["site"] == "amazon")
        assert amazon["status"] == ("saved" if auth_rejected else "loaded")
        assert "PRIVATE-MARKER" not in json.dumps(env)
        assert http.calls == [url] and not browser.calls and entries.size() == 0
        assert http.opts[0].cookies and not http.opts[0].follow_redirects


@pytest.mark.parametrize("case", ["direct", "redirect-in", "redirect-out"])
def test_old_http_entry_cannot_bypass_a_route_only_rule(paths: Paths, case: str) -> None:
    item = ali.url(ali.WELCOME)
    generic = "https://example.test/link"
    requested = generic if case == "redirect-in" else item
    final = generic if case == "redirect-out" else item
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.WELCOME), final=item))
    runner, http = ali.shipped_runner(browser)
    http.reply = EngineReply("ok", 200, final, "text/html", html=ali.RENDERED)
    # Write through Core without site rules, then reopen the same persistent
    # cache under the shipped rules. No direct modification of the stored data.
    with combined(paths, runner, Reader([])) as (old, _, _, _):
        old.chains = chains.http_only([http.id])
        old.sessions = None
        env, result = asyncio.run(old.fetch(requested))
        assert result.cache_ref and result.step == "http" and "0.99" in env["markdown"]
        cursor = Cursor(result.cache_ref, env["cached_at"], 1)

    with combined(paths, runner, Reader([])) as (app, _, _, pace):
        app.sessions = None
        if requested == item:
            app.slots[http.id] = chains.Slot(ali.Desc(ali.WELCOME), "free")
        for fresh in (False, True):
            with pytest.raises(cache.EntryGone):
                opts = chains.RequestOpts(cursor=cursor, fresh=fresh)
                asyncio.run(app.fetch(requested, opts=opts))
        assert http.calls == [requested] and not browser.calls and not pace.calls
        clean, result = asyncio.run(app.fetch(requested))
        assert not result.from_cache and "0.99" not in clean["markdown"]
        if requested == item:
            assert result.step == "route:aliexpress-item" and browser.calls == [item]
            assert "regular prices only" in clean["markdown"] and result.cache_ref
            assert set(ali.all_prices(result.blocks)) == {12.04}
            valid = Cursor(result.cache_ref, clean["cached_at"], 1)
            calls = list(pace.calls)
            for pointer in (None, valid):
                cached, hit = asyncio.run(app.fetch(item, opts=chains.RequestOpts(cursor=pointer)))
                assert hit.from_cache and hit.step == result.step
                assert cached["blocks"] == clean["blocks"] and pace.calls == calls
            assert browser.calls == [item]
        else:
            assert result.status == "error" and result.no_cache and not result.markdown
            assert http.calls == [requested, requested] and not browser.calls


def test_cached_route_name_must_match_the_current_rule(paths: Paths) -> None:
    item = ali.url(ali.WELCOME)
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.WELCOME), final=item))
    runner, http = ali.shipped_runner(browser)
    with combined(paths, runner, Reader([])) as (app, entries, _, _):
        app.sessions = None
        app.slots[http.id] = chains.Slot(ali.Desc(ali.WELCOME), "free")
        env, _ = asyncio.run(app.fetch(item))
        env["engine"]["step"] = "route:other"
        row = entries.put(cache.make_key(item), env)
        assert row is not None
        cursor = Cursor(row.ref, row.cached_at, 1)
        with pytest.raises(cache.EntryGone):
            asyncio.run(app.fetch(item, opts=chains.RequestOpts(cursor=cursor)))
        assert browser.calls == [item]
        _, result = asyncio.run(app.fetch(item))
        assert not result.from_cache and browser.calls == [item, item]


def test_private_sheet_fresh_fallback_and_recovery(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Reader([dict(uk.COOKIES[0], domain="www.amazon.co.uk"), *ali.COOKIES])
    http = uk.Page(GREETING)
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, uk.URL_1D, "text/html", html=GREETING)
    )
    with combined(paths, uk.runner(http, browser), reader) as (app, entries, store, pace):
        # A second store lookup can be invisible at the reader when the
        # in-memory session is still warm.
        lookups: list[Session | None] = []
        original = store.get

        async def counted(name: str) -> Session | None:
            session = await original(name)
            lookups.append(session)
            return session

        monkeypatch.setattr(store, "get", counted)
        with TestClient(authenticated(app)) as client:

            def post(fresh: bool = False) -> dict:
                before = len(lookups)
                request = {"format": "json", "url": uk.URL_1D, "fresh": fresh}
                response = client.post("/v0/fetch", json=request)
                assert response.status_code == 200
                assert len(lookups) == before + 1
                return json.loads(response.json()["blocks"][0])

            now = [0.0]
            store.clock = lambda: now[0]
            first = post()
            assert "your own" in first["markdown"] and not first["from_cache"]
            assert "Hello, Pat" not in json.dumps(first)
            kinds = [b["type"] for b in first["blocks"]]
            assert kinds[:2] == ["product_facts", "variants"]
            assert kinds.count("links") == 1 and set(kinds[2:]) <= {"links", "images", "table"}
            assert all("your own" in b["prices"] for b in first["blocks"][:2])
            assert http.opts[0].cookies and http.opts[1].cookies
            session = lookups[0]
            assert session is not None
            key = cache.make_key(uk.URL_1D, session.cache_scope, cache_variant="session")
            fallback_key = cache.make_key(uk.URL_1D, session.cache_scope)
            assert entries.get(key) and entries.get(cache.make_key(uk.URL_1D)) is None
            # Both variants must be invalidated on a fresh logged-out fallback.
            assert entries.put(fallback_key, dict(first, markdown="stale fallback"))
            for _ in range(24):
                now[0] += 3600
                hit = post()
                assert hit["from_cache"] and hit["blocks"] == first["blocks"]
            assert len(pace.calls) == len(http.calls) == 2
            assert reader.reads == 1
            other = asyncio.run(original("aliexpress"))
            assert other is not None and other.state == "logged_in"
            http.status = 503
            for _ in range(10):
                fallback = post(fresh=True)
                assert fallback["status"] == "blocked"
                assert "Amazon access challenge" in json.dumps(fallback)
                assert not browser.calls and http.opts[-1].cookies
                assert entries.size() == 0
            assert reader.reads == 2
            assert asyncio.run(original("aliexpress")) is other
            http.status = 200
            restored = post()
            assert not restored["from_cache"] and "your own" in restored["markdown"]
            assert len(http.opts) == 14 and http.opts[-1].cookies
            assert entries.get(key) is not None and entries.get(fallback_key) is None
            recovered = lookups[-1]
            assert recovered is session
            assert entries.get(
                cache.make_key(uk.URL_1D, recovered.cache_scope, cache_variant="session")
            )
            assert entries.get(cache.make_key(uk.URL_1D)) is None
            assert len(pace.calls) == len(http.calls) == 14
            assert reader.reads == 2
    rows = list(reversed(stats.recent(paths.stats_db, 40)))
    assert [bool(r["cache_hit"]) for r in rows] == [False] + [True] * 24 + [False] * 11
    assert all(row["route"] == "amazon-variants" for row in rows if not row["cache_hit"])
    assert all(r["domain"] == "www.amazon.co.uk" for r in rows)
    assert "B0GC4RH7HT" not in json.dumps(rows)


def test_rejected_login_expires_and_refresh_recovers(paths: Paths, monkeypatch) -> None:
    signin = "/ap/signin"

    class LoginWall(uk.Page):
        rejects = True

        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            if url == uk.URL_1D and self.rejects and opts.cookies:
                self.calls.append(url)
                self.opts.append(opts)
                return EngineReply("ok", 302, url, redirect_to=signin)
            return await super().fetch(url, opts)

    reader = Reader(uk.COOKIES[:1])
    http = LoginWall(GREETING)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))
    warning = "Amazon login expired: run /web:login amazon to sign in again"
    monkeypatch.setattr(reader, "list_items", lambda _vault: [])
    with combined(paths, runner, reader) as (app, _, store, _):
        now = 0.0
        store.clock = lambda: now

        async def exercise() -> None:
            nonlocal now
            for i in range(100):
                now = i * 36
                env, result = await app.fetch(uk.URL_1D)
                assert result.status == ("blocked" if i < 2 else "ok")
                assert "your own, logged in" not in env["markdown"]
                assert (warning in env["warnings"]) == (i >= 1)
            assert reader.reads == 2
            assert all(opts.cookies for opts in http.opts[:2])
            assert all(not opts.cookies for opts in http.opts[2:])
            status = next(item for item in store.status() if item["site"] == "amazon")
            assert status["status"] == "expired"
            assert status["message"] == "Login expired: run /web:login amazon"

            http.rejects = False
            assert (await store.refresh())["status"] == "refreshed"
            status = next(item for item in await store.verify("amazon") if item["site"] == "amazon")
            assert status["status"] == "loaded"
            env, _ = await app.fetch(uk.URL_1D)
            assert "your own, logged in" in env["markdown"]
            assert warning not in env["warnings"] and reader.reads == 3

            # A re-read must survive a signed-in response before earning another retry.
            http.rejects = True
            env, result = await app.fetch(uk.URL_1D, opts=chains.RequestOpts(fresh=True))
            assert result.status == "blocked" and warning not in env["warnings"]
            http.rejects = False
            env, result = await app.fetch(uk.URL_1D, opts=chains.RequestOpts(fresh=True))
            assert result.cache_variant == "session" and reader.reads == 4
            now += 3600
            http.rejects = True
            env, result = await app.fetch(uk.URL_1D, opts=chains.RequestOpts(fresh=True))
            assert result.status == "blocked" and warning not in env["warnings"]
            http.rejects = False
            env, result = await app.fetch(uk.URL_1D, opts=chains.RequestOpts(fresh=True))
            assert result.cache_variant == "session" and reader.reads == 5

        asyncio.run(exercise())


def test_aliexpress_sliders_keep_the_jar(paths: Paths) -> None:
    body = (ali.FIX / "punish.jsonp").read_bytes()
    slot = ali.pdp_capture(ali.A)
    challenge = Captured(slot.url, 200, "application/javascript", body)
    browser = ali.Browser(ali.page(challenge))
    runner, _ = ali.shipped_runner(browser)
    reader = Reader(ali.COOKIES)
    with combined(paths, runner, reader) as (app, entries, store, _):
        now = 0.0
        store.clock = lambda: now

        async def exercise() -> None:
            nonlocal now
            for i in range(20):
                now = i * 180
                _, result = await app.fetch(ali.url(ali.A))
                assert result.status == "blocked" and result.no_cache
            assert reader.reads == 1 and entries.size() == 0
            assert len(browser.opts) == 20
            assert all(ali.ae._login_marker(opts.cookies or []) for opts in browser.opts)

        asyncio.run(exercise())


@pytest.mark.parametrize("session", ["amazon", "uk-shop"])
@pytest.mark.parametrize(
    ("name", "value", "verified"),
    [
        ("preference", "region", False),
        ("sess-at-acbuk", "", False),
        ("at-acbuk", "  ", False),
        ("sess-at-acbuk", "fixture", False),
        ("at-acbuk", "fixture", True),
    ],
)
def test_private_swatch_requires_its_own_applicable_login(
    paths: Paths, session: str, name: str, value: str, verified: bool
) -> None:
    page_only = dict(uk.COOKIES[0], path="/dp")
    root = dict(uk.COOKIES[0], name=name, value=value)
    http = uk.Page(GREETING)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))
    opts = chains.RequestOpts(session=session)
    with combined(paths, runner, Reader([page_only, root])) as (app, _, _, _):
        for repeat in (False, True):
            env, result = asyncio.run(app.fetch(uk.URL_1D, opts=opts))
            assert result.from_cache is repeat and result.cache_variant == "session"
            facts, variants = env["blocks"][:2]
            assert "your own" in facts["prices"] and facts["price"]["amount"] == 17.19
            assert len(variants["rows"]) == 2
            if verified:
                assert len(http.calls) == 2 and not env["warnings"]
                assert [c["path"] for c in http.opts[1].cookies or []] == ["/"]
                assert "your own" in variants["prices"] and all(
                    r["price"] for r in variants["rows"]
                )
            else:
                assert http.calls == [uk.URL_1D] and env["warnings"]
                assert "2 variant(s) not priced" in env["markdown"]
                assert "your own" not in variants["prices"]
                assert all(r["price"] is None and r["was"] is None for r in variants["rows"])
            assert not uk.amazon._answers


@pytest.mark.parametrize("session", ["amazon", "uk-shop"])
@pytest.mark.parametrize(
    ("name", "value"), [("preference", "region"), ("at-acbuk", ""), ("sess-at-acbuk", " ")]
)
def test_private_product_requires_login_before_trusting_greeting(
    paths: Paths, session: str, name: str, value: str
) -> None:
    jar = [dict(uk.COOKIES[0], name=name, value=value)]
    http = uk.Page(GREETING)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))
    with combined(paths, runner, Reader(jar)) as (app, entries, _, _):
        for _ in range(2):
            env, result = asyncio.run(
                app.fetch(uk.URL_1D, opts=chains.RequestOpts(session=session))
            )
            assert not result.from_cache and result.no_cache and not result.cache_variant
            assert result.warnings and "your own" not in env["markdown"]
            assert all(row["price"] is None for row in env["blocks"][1]["rows"])
        assert entries.size() == 0 and http.calls == [uk.URL_1D, uk.URL_1D]
        assert all(opts.cookies is None for opts in http.opts)


def test_product_redirect_cannot_keep_a_host_only_login(paths: Paths) -> None:
    class Redirect(uk.Page):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            reply = await super().fetch(url, opts)
            if url == uk.URL_1D:
                reply.final_url = url.replace("www.amazon.co.uk", "amazon.co.uk")
            return reply

    reader = Reader([dict(uk.COOKIES[0], domain="www.amazon.co.uk")])
    http = Redirect(GREETING)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))
    with combined(paths, runner, reader) as (app, entries, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.no_cache and not result.cache_variant and entries.size() == 0
        assert http.calls == [uk.URL_1D] and result.warnings
        assert "your own" not in env["markdown"]
        assert all(row["price"] is None for row in env["blocks"][1]["rows"])


def test_private_swatch_host_change_keeps_rows_unpriced(paths: Paths) -> None:
    class Redirect(uk.Page):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            reply = await super().fetch(url, opts)
            if uk.amazon.SLOT_PATH in url:
                reply.final_url = url.replace("www.amazon.co.uk", "amazon.co.uk")
            return reply

    reader = Reader([dict(uk.COOKIES[0], domain="www.amazon.co.uk")])
    http = Redirect(GREETING)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))
    with combined(paths, runner, reader) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert http.opts[1].cookies and not http.opts[1].follow_redirects
        assert result.status == "ok" and result.warnings
        variants = env["blocks"][1]
        assert "your own" not in variants["prices"]
        assert len(variants["rows"]) == 2 and all(r["price"] is None for r in variants["rows"])


def test_token_change_before_route_cannot_switch_accounts(paths: Paths) -> None:
    reader = Reader(uk.COOKIES[:1])
    http = uk.Page(GREETING)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))

    class Rotate(uk.amazon.AmazonRoute):
        async def run(self, ctx: routes.RouteContext) -> routes.RouteResult:
            reader.jar = [dict(uk.COOKIES[0], value=secrets.token_hex(16))]
            reader.set(secrets.token_bytes(16))
            return await super().run(ctx)

    with combined(paths, runner, reader) as (app, entries, _, _):
        app.routes[Rotate.name] = Rotate()
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert reader.reads == 1 and all(opts.cookies is None for opts in http.opts)
        assert "logged out" in env["markdown"] and result.no_cache
        assert entries.size() == 0
        app.routes = routes.load()
        _, recovered = asyncio.run(app.fetch(uk.URL_1D))
        assert reader.reads == 2 and http.opts[-1].cookies
        assert recovered.cache_ref and recovered.cache_variant == "session"


def test_token_change_during_pacing_keeps_original_mask_and_stops_private_swatch(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = secrets.token_hex(16)
    reader = Reader([dict(uk.COOKIES[0], value=marker)])
    http = uk.Page(GREETING)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))

    class Reflected(uk.amazon.AmazonRoute):
        async def run(self, ctx: routes.RouteContext) -> routes.RouteResult:
            result = await super().run(ctx)
            result.markdown += marker
            return result

    async def rotate(url: str) -> float:
        if uk.amazon.SLOT_PATH in url:
            reader.set(secrets.token_bytes(16))
        return 0.0

    with combined(paths, runner, reader) as (app, entries, _, pace):
        app.routes[Reflected.name] = Reflected()
        monkeypatch.setattr(pace, "wait", rotate)
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert reader.reads == 1 and http.calls == [uk.URL_1D]
        assert result.warnings and not result.cache_ref and entries.size() == 0
        assert "2 variant(s) not priced" in result.markdown and "<secret>" in result.markdown
        assert marker not in json.dumps(env)


@pytest.mark.parametrize(
    ("session", "marker"),
    [
        ("shop", {"name": "preference", "value": "region"}),
        ("aliexpress", {"value": ""}),
        ("aliexpress", {"name": "xman_us_t", "value": "x_lid="}),
        ("aliexpress", {"domain": "login.aliexpress.com"}),
        ("aliexpress", {"path": "/login"}),
        ("aliexpress", {"expires": 1}),
    ],
)
def test_ineligible_session_keeps_only_regular_prices(
    paths: Paths, session: str, marker: dict
) -> None:
    jar = [dict(ali.COOKIES[0], **marker)]
    url = ali.url(ali.WELCOME)
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.WELCOME), final=url), after=jar)
    runner, _ = ali.shipped_runner(browser)
    with combined(paths, runner, Reader(jar)) as (app, entries, _, _):
        env, result = asyncio.run(app.fetch(url, opts=chains.RequestOpts(session=session)))
        assert result.status == "ok" and result.no_cache and not result.cache_variant
        assert "regular prices only" in env["markdown"] and "4.89" not in env["markdown"]
        assert set(ali.all_prices(result.blocks)) == {12.04}
        assert entries.size() == 0
        if session == "shop":
            assert browser.opts[0].cookies == [
                dict(c, domain=".aliexpress.com", path="/") for c in ali.ae.REGION_COOKIES
            ]


def test_token_change_while_waiting_for_item_stops_browser(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Reader(ali.COOKIES)
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.A)))
    runner, _ = ali.shipped_runner(browser)

    async def rotate(url: str) -> float:
        reader.set(secrets.token_bytes(16))
        return 0.0

    with combined(paths, runner, reader) as (app, entries, _, pace):
        monkeypatch.setattr(pace, "wait", rotate)
        _, result = asyncio.run(app.fetch(ali.url(ali.A)))
        assert result.status == "error" and result.no_cache and not result.blocks
        assert not browser.calls and not entries.size() and reader.reads == 1


def test_alias_cannot_gain_cookie_access_through_canonicalization(paths: Paths) -> None:
    url = ali.url(ali.WELCOME)
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.WELCOME), final=url))
    runner, _ = ali.shipped_runner(browser)
    with combined(paths, runner, Reader(ali.COOKIES)) as (app, entries, _, _):
        # The custom session covers .com only, while this request started on .us.
        opts = chains.RequestOpts(session="shop")
        _, result = asyncio.run(app.fetch(url.replace(".com/", ".us/"), opts=opts))
        assert result.status == "ok" and result.no_cache and not result.cache_variant
        assert set(ali.all_prices(result.blocks)) == {12.04}
        assert not any(c["name"] == "_hvn_login" for c in browser.opts[0].cookies or [])
        assert entries.size() == 0


def test_private_session_ocr_keys_and_locked_cursor(paths: Paths) -> None:
    reader = Reader(ali.COOKIES)
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.A)))
    runner, _ = ali.shipped_runner(browser)
    parser = ali.OcrParser("ocr", markdown="Fixture image text")
    runner.engines["ocr"] = chains.Slot(parser, "free")
    runner.engines["scrapling-http"] = chains.Slot(ali.Desc(ali.A), "free")
    url = ali.url(ali.A)
    with combined(paths, runner, reader) as (app, entries, _, pace):
        plain, first = asyncio.run(app.fetch(url))
        assert first.cache_variant == "session" and not first.no_cache and first.cache_ref
        assert not parser.calls and len(pace.calls) == 2
        ocr, second = asyncio.run(app.fetch(url, opts=chains.RequestOpts(ocr=True)))
        assert not second.from_cache and "Fixture image text" in ocr["markdown"]
        assert second.cache_ref and first.cache_ref != second.cache_ref
        assert entries.get(first.cache_ref.partition(".")[0])
        assert entries.get(second.cache_ref.partition(".")[0])
        again, hit = asyncio.run(app.fetch(url))
        assert (
            hit.from_cache and hit.cache_variant == "session" and again["blocks"] == plain["blocks"]
        )
        assert len(browser.calls) == 2
        cursor = Cursor(first.cache_ref, plain["cached_at"], 0)
        reader.available = False
        with pytest.raises(cache.EntryGone):
            asyncio.run(app.fetch(url, opts=chains.RequestOpts(cursor=cursor)))
        locked, result = asyncio.run(app.fetch(url))
        assert (
            not result.from_cache
            and result.no_cache
            and "regular prices only" in locked["markdown"]
        )
        reader.available = True
        reader.fail = True
        before = reader.reads
        _, failed = asyncio.run(app.fetch(url, opts=chains.RequestOpts(fresh=True)))
        assert reader.reads == before + 1 and failed.no_cache and not failed.cache_variant


def test_private_route_masks_before_page_and_product_clipping(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frankenweb.engines.base import EngineContext
    from frankenweb.engines.html_to_markdown import Converter

    marker = "synthetic-session-reference"
    split = marker.replace("session", "<bdi>session</bdi>")

    def echo(cap: int) -> str:
        return "x" * (cap + 1 - len(marker)) + split

    html = (
        f"<title>{echo(1024)}</title>"
        '<span id="nav-link-accountList-nav-line-1">Hello, Pat</span>'
        '<div id="productTitle">Widget</div><span id="priceblock_ourprice">£17.19</span>'
        f'<span id="sellerProfileTriggerId">{echo(120)}</span>'
        f'<div id="deliveryBlockMessage">{echo(160)}</div>'
        f'<a href="/details">{echo(300)}</a>' + "<p>More product details</p>" * 20
    )
    http = uk.Page(html)
    runner = uk.runner(http, FakeBrowser("patchright-stealth"))
    reader = Reader([dict(uk.COOKIES[0], value=marker)])
    timeouts = []
    original = chains.Runner.convert_page

    async def track(self, html, url, *, timeout_s):
        timeouts.append(timeout_s)
        return await original(self, html, url, timeout_s=timeout_s)

    monkeypatch.setattr(chains.Runner, "convert_page", track)
    with combined(paths, runner, reader) as (app, entries, _, pace):
        app.main_content = None
        app.converter = Converter(EngineContext("html-to-markdown", "4.0.3"))
        with TestClient(authenticated(app)) as client:
            opts = {
                "url": uk.URL_1D,
                "format": ["markdown", "json"],
                "fields": ["meta", "body", "blocks"],
                "timeout": 10,
                "max_chars": 100,
            }
            cursor = None
            for i in range(3):
                request = opts | ({"max_chars": None} if i == 1 else {})
                if i == 2:
                    request |= {"cursor": cursor, "fresh": True}
                response = client.post("/v0/fetch", json=request)
                assert response.status_code == 200
                md, data = response.json()["blocks"]
                env = json.loads(data)
                assert env["engine"]["step"] == "route:amazon-variants"
                assert env["from_cache"] is bool(i)
                assert marker[:12] not in md + data
                assert env["title"].endswith("<secret>")
                facts, links = env["blocks"]
                assert facts["seller"].endswith("<secret>") and facts["delivery"].endswith(
                    "<secret>"
                )
                assert "your own" in facts["prices"]
                assert links["items"][0]["text"].endswith("<secret>")
                if i == 1:
                    assert md.count("### Links") == 1 and "https://www.amazon.co.uk/details" in md
                else:
                    assert len(md.split("\n---\n\n", 1)[1]) <= 100
                if i == 0:
                    cursor = env["next_cursor"]
                    assert cursor
            assert entries.size() > 0 and http.calls == pace.calls == [uk.URL_1D]
            assert len(timeouts) == 1 and 0 < timeouts[0] < 10


def test_private_description_masks_before_parse_limit(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "synthetic-session-reference"
    login = [dict(ali.COOKIES[0], value=marker)]
    url = ali.url(ali.A)
    browser = ali.Browser(ali.page(ali.pdp_capture(ali.A)), after=login)
    runner, http = ali.shipped_runner(browser)
    body = "<p>Visible " + marker
    monkeypatch.setattr(ali.ae, "DESC_PARSE_CHARS", len(body) - 1)
    http.reply = EngineReply("ok", 200, url, "text/html", raw=body.encode())
    with combined(paths, runner, Reader(login)) as (app, entries, _, _):
        env, _ = asyncio.run(app.fetch(url))
        assert entries.size() > 0 and "your own" in env["markdown"]
        assert "Visible <secret>" in env["markdown"] and marker[:12] not in json.dumps(env)


CHAIN = json.loads((uk.REPO / "tests/fixtures/amazon/dp-redirect-chain.json").read_text())


def _hops(asin: str, foreign: str = "") -> dict[str, str]:
    """The recorded /dp -> /clp -> /dp?... chain (#127), moved to another ASIN."""
    live = CHAIN["hops"][0]["url"].rsplit("/", 1)[1]
    out = {h["url"].replace(live, asin): h["location"].replace(live, asin) for h in CHAIN["hops"]}
    if foreign:
        out[uk.URL_1D] = foreign
    return out


class Hops(uk.Page):
    def __init__(self, hops: dict[str, str]) -> None:
        super().__init__(GREETING)
        self.hops = hops

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        if url in self.hops:
            self.calls.append(url)
            self.opts.append(opts)
            if location := self.hops[url]:
                return EngineReply("ok", 302, url, redirect_to=location)
            return EngineReply("ok", 200, url, "text/html", html=self.html)
        return await super().fetch(url, opts)


def test_signed_in_product_follows_the_same_asin_landing_redirects(paths: Paths) -> None:
    http = Hops(_hops("B0GC4RH7HT"))
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.status == "ok" and result.step == "route:amazon-variants"
        assert result.cache_variant == "session" and not browser.calls
        assert http.calls[:3] == [
            uk.URL_1D,
            "https://www.amazon.co.uk/clp/B0GC4RH7HT?lv=shuf&channelId=415",
            uk.URL_1D + "?lv=shuf&channelId=415&plpRedirect=mhFallback",
        ]
        assert all(o.cookies and not o.follow_redirects for o in http.opts[:3])
        assert env["blocks"][0]["prices"] == "your own, logged in with your Amazon session."


NEUTRAL = "https://www.amazon.co.uk/gp/gateway?token=PRIVATE-MARKER"
OTHER = "https://www.amazon.co.uk/dp/B06XW46R2R"


@pytest.mark.parametrize("landing", [False, True])
def test_signed_in_product_follows_a_neutral_hop(paths: Paths, landing: bool) -> None:
    """Only the end of the chain has to be the product (#182)."""
    hops = _hops("B0GC4RH7HT", NEUTRAL)
    clp, final = list(hops)[1:]
    # The apex host is Amazon UK too, and the landing form may be the last page.
    hops[NEUTRAL] = clp.replace("www.", "")
    hops[clp.replace("www.", "")] = "" if landing else final
    http = Hops(hops)
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.status == "ok" and result.step == "route:amazon-variants"
        assert result.cache_variant == "session" and not browser.calls
        chain = [uk.URL_1D, NEUTRAL, clp.replace("www.", ""), final][: 3 if landing else 4]
        assert http.calls[: len(chain)] == chain
        assert all(o.cookies and not o.follow_redirects for o in http.opts[: len(chain)])
        assert env["blocks"][0]["prices"] == "your own, logged in with your Amazon session."


@pytest.mark.parametrize(
    ("hops", "refused"),
    [
        ({NEUTRAL: OTHER + "?t=PRIVATE-MARKER"}, "/dp/B06XW46R2R"),
        ({NEUTRAL: "/clp/B06XW46R2R?t=PRIVATE-MARKER"}, "/clp/B06XW46R2R"),
        ({NEUTRAL: ""}, "/gp/gateway"),
    ],
)
def test_signed_in_redirect_that_ends_elsewhere_fails_to_the_chain(
    paths: Paths, hops: dict[str, str], refused: str
) -> None:
    end = urljoin(NEUTRAL, hops[NEUTRAL])
    http = Hops({uk.URL_1D: NEUTRAL, end: "", **hops})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        route = result.attempts[0]
        assert route.step == "route:amazon-variants" and route.outcome == "error"
        assert route.reason == f"unexpected product destination: {refused}"
        # Not a final error: the chain went on to its own steps.
        assert len(result.attempts) > 1 and end in http.calls
        assert "PRIVATE-MARKER" not in json.dumps(env)


@pytest.mark.parametrize("neutral", [False, True])
@pytest.mark.parametrize(
    "origin",
    ["https://www.example.com", "http://www.amazon.co.uk", "https://www.amazon.co.uk.example.com"],
)
def test_signed_in_redirect_off_amazon_uk_is_never_requested(
    paths: Paths, origin: str, neutral: bool
) -> None:
    foreign = origin + "/dp/B0GC4RH7HT"
    location = foreign.replace("://", "://user:PRIVATE-MARKER@") + "?t=PRIVATE-MARKER"
    http = Hops({uk.URL_1D: NEUTRAL, NEUTRAL: location} if neutral else {uk.URL_1D: location})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.attempts[0].reason == f"unexpected product destination: {foreign}"
        assert len(result.attempts) > 1
        # Neither the address nor its cookies: every request stayed on Amazon UK.
        assert all(url.startswith("https://www.amazon.co.uk/") for url in http.calls)
        assert "PRIVATE-MARKER" not in json.dumps(env)


def test_signed_in_login_after_a_neutral_hop_stops(paths: Paths) -> None:
    signin = "https://www.amazon.co.uk/ap/signin?openid.return_to=PRIVATE-MARKER"
    http = Hops({uk.URL_1D: NEUTRAL, NEUTRAL: signin, signin: uk.URL_1D + "?th=1"})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, store, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.status == "blocked" and result.no_cache
        assert http.calls == [uk.URL_1D, NEUTRAL] and not browser.calls
        assert uk.amazon.SESSION_BLOCKED in json.dumps(env)
        assert "PRIVATE-MARKER" not in json.dumps(env)
        amazon = next(item for item in store.status() if item["site"] == "amazon")
        assert amazon["status"] == "saved"


def test_signed_in_redirect_loop_stops(paths: Paths) -> None:
    http = Hops({uk.URL_1D: NEUTRAL, NEUTRAL: uk.URL_1D})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        _, result = asyncio.run(app.fetch(uk.URL_1D))
        limit = uk.amazon.MAX_PRODUCT_HOPS
        assert result.attempts[0].reason == (
            f"unexpected product destination: /dp/B0GC4RH7HT (after {limit} redirects)"
        )
        assert http.calls[: limit + 1] == ([uk.URL_1D, NEUTRAL] * limit)[: limit + 1]
        assert NEUTRAL not in http.calls[limit + 1 :]


CLP = "https://www.amazon.co.uk/clp/B0GC4RH7HT"
FULL = uk.URL_1D + uk.amazon.FULL_PAGE
# The /clp layout has the product, but nothing our parser knows (#182).
SHORT_CLP = '<span id="nav-link-accountList-nav-line-1">Hello, Pat</span><h1>Air duster</h1>'
LONG_CLP = SHORT_CLP + "<p>A long description of the duster and how it works.</p>" * 60
# A frame without the product, and variants without a price or rating.
SHELL_CLP = LONG_CLP + '<div id="dp-container"></div>'
VARIANTS_CLP = (
    LONG_CLP
    + """<script id="twister-js-init-dpx-data">var dataToReturn = {"dimensions":["color_name"],
"variationValues":{"color_name":["Red","Blue"]},"variationDisplayLabels":{"color_name":"Colour"},
"dimensionToAsinMap":{"0":"B0GC4RH7HT","1":"B000000002"},"currentAsin":"B0GC4RH7HT",
"parentAsin":"B000000009"};</script>"""
)


class Landing(uk.Page):
    """Signed-in requests are answered from replies, logged-out ones with the product."""

    def __init__(self, replies: dict[str, EngineReply | Exception]) -> None:
        super().__init__()
        self.replies: dict[str, EngineReply | Exception] = {
            uk.URL_1D: EngineReply("ok", 302, uk.URL_1D, redirect_to=CLP),
            **replies,
        }

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        if opts.cookies and url in self.replies:
            self.calls.append(url)
            self.opts.append(opts)
            reply = self.replies[url]
            if isinstance(reply, Exception):
                raise reply
            return reply
        return await super().fetch(url, opts)

    def signed_in(self) -> list[str]:
        """The pages asked for with cookies; variant price calls are left out."""
        asked = zip(self.calls, self.opts, strict=True)
        return [u for u, o in asked if o.cookies and "/ajax/" not in u]


def _page(url: str, html: str) -> EngineReply:
    return EngineReply("ok", 200, url, "text/html", html=html)


def _cut(url: str) -> EngineReply:
    return EngineReply("failed", 200, url, cut_document="pdf")


def _gone(url: str) -> EngineReply:
    return EngineReply("not_found", 404, url, "text/html", html="Gone")


NO_FACTS = "/clp page: no product facts"
# What a /clp page can answer without product facts, and the reason it gives.
LANDINGS = {
    "short": (_page(CLP, SHORT_CLP), "/clp page: not a product page"),
    "long": (_page(CLP, LONG_CLP), NO_FACTS),
    "shell": (_page(CLP, SHELL_CLP), "/clp page: a page frame without the product"),
    "variants": (_page(CLP, VARIANTS_CLP), NO_FACTS),
    "gone": (_gone(CLP), "/clp page: HTTP 404"),
    "document": (_cut(CLP), "/clp page: document"),
}
# What the full page can answer without the product, and the reason it gives.
FULL_PAGES: dict[str, tuple[EngineReply | Exception, str]] = {
    "landing": (EngineReply("ok", 302, FULL, redirect_to=CLP), ""),
    "other": (
        EngineReply("ok", 302, FULL, redirect_to=OTHER + "?t=PRIVATE-MARKER"),
        "unexpected product destination: /dp/B06XW46R2R",
    ),
    "down": (EngineReply("failed", 0, FULL), "HTTP 0"),
    "error": (EngineReply("failed", 500, FULL), "HTTP 500"),
    "gone": (_gone(FULL), "HTTP 404"),
    "empty": (_page(FULL, "<p>Nothing</p>"), "not a product page"),
    "shell": (_page(FULL, SHELL_CLP), "a page frame without the product"),
    "document": (_cut(FULL), "document"),
    "too large": (budget.LimitExceeded(), "route resource limit"),
}


@pytest.mark.parametrize("landing", LANDINGS)
def test_signed_in_landing_page_without_facts_asks_for_the_full_page(
    paths: Paths, landing: str
) -> None:
    http = Landing({CLP: LANDINGS[landing][0], FULL: _page(FULL, GREETING)})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.status == "ok" and result.step == "route:amazon-variants"
        assert result.cache_variant == "session" and not browser.calls
        assert http.signed_in() == [uk.URL_1D, CLP, FULL]
        assert not any(o.follow_redirects for o in http.opts)
        assert env["blocks"][0]["type"] == "product_facts"
        assert env["blocks"][0]["prices"] == "your own, logged in with your Amazon session."


@pytest.mark.parametrize(
    ("landing", "full"),
    [
        *(("long", full) for full in FULL_PAGES),
        *((landing, "gone") for landing in LANDINGS if landing != "long"),
    ],
)
def test_signed_in_landing_page_without_facts_goes_on_to_http(
    paths: Paths, landing: str, full: str
) -> None:
    """Whatever the full page gives, short of a login or CAPTCHA, http still reads (#182)."""
    clp, why = LANDINGS[landing]
    answer, full_why = FULL_PAGES[full]
    reason = f"{why}; full page: {full_why or why}"
    http = Landing({CLP: clp, FULL: answer, OTHER: _page(OTHER, GREETING)})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert (result.attempts[0].outcome, result.attempts[0].reason) == ("error", reason)
        # The logged-out read still answers, with facts, and the full page was asked once.
        assert result.status == "ok" and result.step == "http" and not browser.calls
        assert env["blocks"][0]["type"] == "product_facts"
        assert "your own" not in env["markdown"] and "PRIVATE-MARKER" not in json.dumps(env)
        assert http.signed_in()[:3] == [uk.URL_1D, CLP, FULL]
        assert http.signed_in().count(FULL) == 1


@pytest.mark.parametrize(
    ("wall", "reason"),
    [
        (
            EngineReply("ok", 302, FULL, redirect_to="/ap/signin?openid.return_to=PRIVATE-MARKER"),
            uk.amazon.SESSION_BLOCKED,
        ),
        (_page(FULL, "<title>Robot Check</title>"), "Amazon access challenge"),
    ],
)
def test_signed_in_wall_on_the_full_page_stops(
    paths: Paths, wall: EngineReply, reason: str
) -> None:
    http = Landing({CLP: _page(CLP, LONG_CLP), FULL: wall})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        env, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.status == "blocked" and result.no_cache and not browser.calls
        assert http.calls == [uk.URL_1D, CLP, FULL]
        assert result.attempts[0].reason == f"{NO_FACTS}; full page: {reason}"
        assert "PRIVATE-MARKER" not in json.dumps(env)


def test_signed_in_product_page_without_facts_goes_on_to_http(paths: Paths) -> None:
    http = Landing({uk.URL_1D: _page(uk.URL_1D, "<p>Nothing</p>")})
    browser = FakeBrowser("patchright-stealth")
    with combined(paths, uk.runner(http, browser), Reader(uk.COOKIES)) as (app, _, _, _):
        _, result = asyncio.run(app.fetch(uk.URL_1D))
        assert result.attempts[0].reason == "not a product page"
        assert result.status == "ok" and result.step == "http" and result.blocks
        assert http.signed_in() == [uk.URL_1D]


@pytest.mark.parametrize("landing", ["short", "long", "shell", "variants"])
def test_logged_out_landing_page_without_facts_is_not_a_product(landing: str) -> None:
    clp, reason = LANDINGS[landing]

    class Followed(uk.Page):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            self.calls.append(url)
            return clp

    http = Followed()
    browser = FakeBrowser("patchright-stealth", reply=_page(uk.URL_1D, uk.PAGE_1D))
    res = asyncio.run(uk.runner(http, browser).run(uk.URL_1D))
    assert (res.attempts[0].outcome, res.attempts[0].reason) == ("error", reason)
    assert res.status == "ok" and res.step == "stealth" and res.blocks
    assert http.calls[0] == uk.URL_1D and FULL not in http.calls


def test_logged_out_product_with_landing_query_reads(paths: Paths) -> None:
    final = uk.URL_1D + "?lv=shuf&channelId=415&plpRedirect=mhFallback"

    class Followed(uk.Page):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            reply = await super().fetch(url, opts)
            if url == uk.URL_1D:
                reply.final_url = final
            return reply

    http = Followed()
    res = asyncio.run(uk.runner(http, FakeBrowser("patchright-stealth")).run(uk.URL_1D))
    assert res.status == "ok" and res.step == "route:amazon-variants" and res.markdown
