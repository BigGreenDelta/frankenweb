"""Offline normal read path, including the browser adapter's readiness wait."""

import asyncio
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from frankenweb import cache, chains, core, extraction
from frankenweb.engines import _browser
from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.envelope import budget
from frankenweb.paths import Paths
from frankenweb.secrets import TokenHolder
from frankenweb.sessions import OpSessionStore, refs_from

ROOT = Path(__file__).resolve().parents[1]
URL = "https://example.test/items/desk"
QUOTE_URL = "https://quotes.toscrape.com/js-delayed/"
QUOTE_SHELL = (
    "<h1>Quotes to Scrape</h1><script src='/app.js'></script><div id='quotesPlaceholder'></div>"
)
QUOTES = (
    "An hour in the garden made the work easier.",
    "The lantern showed only the next turn.",
    "A good map leaves space for a path.",
    "At dawn the water held the colour of the sky.",
    "She carried the song home in her head.",
    "We traded stories while the bread cooled.",
    "He wrote the address on a folded receipt.",
    "The pebbles clicked as the tide went out.",
    "Each window had a different view of the hill.",
    "The last chair was left beside the door.",
)
TABLE = "<table><caption>Files</caption><tbody></tbody></table>"
MODEL = "<main><h1>Desk stand</h1><p>Likes: 12</p>" + TABLE + "</main>"
FILE = '<a href="/files/base.stl">base.stl</a>'


def html(content: str) -> str:
    return f"<html><body>{content}</body></html>"


class Guard(chains.DenyAll):
    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        pytest.fail(f"unexpected guard request for {req.step}")


class ReplayPage:
    def __init__(self, initial: str, rendered: str, delay: float) -> None:
        self.initial, self.rendered, self.delay = initial, rendered, delay
        self.now = 10.0
        self.url = ""
        self.navigations: list[str] = []
        self.waits: list[tuple[str, float]] = []

    def on(self, event: str, _: Any) -> None:
        assert event == "response"

    async def goto(self, url: str, **_: Any) -> SimpleNamespace:
        self.url = url
        self.navigations.append(url)
        return SimpleNamespace(status=200, headers={"content-type": "text/html"})

    async def wait_for_load_state(self, state: str, **_: Any) -> None:
        assert state == "load"

    async def content(self) -> str:
        return self.initial if self.now < 10 + self.delay else self.rendered

    async def wait_for_selector(self, selector: str, *, timeout: float) -> None:
        self.waits.append((selector, timeout))
        if self.delay > timeout / 1000:
            self.now += timeout / 1000
            raise TimeoutError
        self.now += self.delay

    async def new_context(self, **_: Any) -> ReplayPage:
        return self

    async def new_page(self) -> ReplayPage:
        return self

    async def close(self) -> None:
        pass


def app(
    paths: Paths,
    reply: EngineReply,
    browser: _browser.PageBrowser | None = None,
    hint: str = "",
    *,
    shipped: bool = False,
) -> tuple[core.Core, FakeFetcher]:
    source = FakeFetcher("http", reply=reply)
    doc = tomllib.loads((ROOT / "chains.toml").read_text())
    doc["steps"].update({"http": ["http"], "browser": ["browser"], "stealth": [], "paid": ["paid"]})
    if not shipped:
        doc["site"] = [{"match": "example.test/items/*", "files_container": hint}] if hint else []
    conf = chains.parse(doc)
    converter = Converter(EngineContext("html-to-markdown", "test"))
    router = core.Core(
        paths, "fixture", TokenHolder(), None, chains=conf, guard=Guard(), converter=converter
    )
    router.slots = {"http": chains.Slot(source, "free"), "paid": chains.Slot(source, "paid")}
    if browser:
        router.slots["browser"] = chains.Slot(browser, "free")
    return router, source


def browser(monkeypatch: pytest.MonkeyPatch, page: ReplayPage) -> _browser.PageBrowser:
    engine = _browser.PageBrowser(EngineContext("browser", "test"))

    async def ensure() -> ReplayPage:
        return page

    monkeypatch.setattr(engine, "_ensure", ensure)
    clock = SimpleNamespace(monotonic=lambda: page.now)
    monkeypatch.setattr(_browser, "time", clock)
    monkeypatch.setattr(chains, "time", clock)
    return engine


def reply(body: str, url: str = URL) -> EngineReply:
    return EngineReply("ok", 200, url, "text/html", html=html(body))


@pytest.mark.parametrize("delay", [0.45, 9.0])
def test_t3_delayed_quotes(paths: Paths, monkeypatch: pytest.MonkeyPatch, delay: float) -> None:
    rendered = "<h1>Quotes to Scrape</h1>" + "".join(
        f'<div class="quote"><span class="text">{text}</span></div>'
        for text in (*QUOTES, QUOTES[0])
    )
    page = ReplayPage(html(QUOTE_SHELL), html(rendered), delay)
    router, source = app(paths, reply(QUOTE_SHELL, QUOTE_URL), browser(monkeypatch, page))
    env, result = asyncio.run(router.fetch(QUOTE_URL, timeout_s=2))
    assert source.calls == page.navigations == [QUOTE_URL]
    assert len(page.waits) == 1
    assert page.now <= 12
    if delay < 2:
        assert result.status == "ok"
        assert QUOTES[-1] in env["markdown"]
        assert [q["name"] for q in env["extraction"]["fields"]["quotes"]["value"]] == list(QUOTES)
    else:
        assert result.status == "error"
        assert env["extraction"]["kind"] == "unknown"
        assert env["extraction"]["fields"]["quotes"]["state"] == "missing"
        assert result.attempts[-1].reason == "deadline reached"


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("github-login-wall", "login required"),
        ("amazon-login-wall", "login required"),
        ("captcha", "CAPTCHA required"),
        ("form", "login required"),
    ],
)
def test_t4_confirmed_barriers_stop(paths: Paths, fixture: str, reason: str) -> None:
    if fixture in {"github-login-wall", "amazon-login-wall"}:
        location = ROOT / "corpus" / "fixtures" / fixture / "manifest.json"
        capture = json.loads(location.read_text())["exchanges"][0]
        response = EngineReply(
            "ok",
            capture["status"],
            capture["url"],
            "text/html",
            redirect_to=capture["headers"]["location"],
        )
    elif fixture == "captcha":
        response = reply(
            "<main><h1>Verify you are human</h1><form><div data-sitekey='test'></div></form></main>"
        )
    else:
        response = reply("<main><h1>Sign in</h1><form><input type='password'></form></main>")
    router, source = app(paths, response, shipped=True)
    env, result = asyncio.run(router.fetch(response.final_url))
    assert result.status == "blocked"
    assert source.calls == [response.final_url] and not source.opts[0].cookies
    assert len(result.attempts) == 1 and result.credits == 0
    detail = f"{reason} (HTTP {response.http_status})"
    assert result.attempts[0].reason == detail
    assert f"http: blocked ({detail})" in env["warnings"]
    assert env["extraction"]["fields"]["barrier"]["value"] == reason
    assert not env["markdown"]


def test_t4_article_sign_in_link_is_readable(paths: Paths) -> None:
    body = "The timetable changes on Monday, with extra trains stopping at the harbour. " * 20
    article = (
        f"<article><h1>Rail timetable</h1><p>{body}</p>"
        '<a href="/login">Sign in to continue</a></article>'
    )
    router, source = app(paths, reply(article))
    env, result = asyncio.run(router.fetch(URL))
    assert result.status == "ok" and "extra trains" in env["markdown"]
    assert source.calls == [URL] and len(result.attempts) == 1


def test_t4_guest_and_signed_prices_stay_isolated(paths: Paths) -> None:
    class SyntheticSession(TokenHolder):
        @property
        def loaded(self) -> bool:
            return True

        def read(self, ref: str, *, fresh: bool = False) -> bytes:
            assert ref == "op://fixture/shop/state"
            return (
                b'{"cookies":[{"name":"fixture-session","value":"synthetic-marker",'
                b'"domain":"example.test","path":"/","secure":true,"expires":-1}]}'
            )

    class Products(FakeFetcher):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            self.calls.append(url)
            price = "81.99" if opts.cookies else "123.45"
            product = {
                "@type": "Product",
                "name": "Desk stand",
                "url": url,
                "sku": "base",
                "offers": {"@type": "Offer", "price": price, "priceCurrency": "GBP"},
            }
            return reply(
                f"<h1>Desk stand</h1><p>Price GBP {price}</p>"
                f'<script type="application/ld+json">{json.dumps(product)}</script>',
                url,
            )

    router, _ = app(paths, reply(""))
    source = Products("http")
    router.slots["http"] = chains.Slot(source, "free")
    router.sessions = OpSessionStore(
        refs_from({"shop": ("op://fixture/shop/state", ("example.test",))}), SyntheticSession()
    )
    assert router.chains
    router.cache = cache.Cache(paths.cache, router.chains)
    try:
        signed, _ = asyncio.run(router.fetch(URL, opts=chains.RequestOpts(session="shop")))
        guest, _ = asyncio.run(router.fetch(URL))
        cached_guest, hit = asyncio.run(router.fetch(URL))
        assert [signed["status"], guest["status"], cached_guest["status"]] == ["ok"] * 3
        assert "81.99" in signed["markdown"] and "synthetic-marker" not in json.dumps(signed)
        for result in (guest, cached_guest):
            assert result["extraction"]["fields"]["price"]["value"] == "123.45"
            assert "81.99" not in json.dumps(result)
        assert hit.from_cache and source.calls == [URL, URL]
    finally:
        router.cache.close()


def test_an_empty_app_with_a_long_header_is_incomplete(paths: Paths) -> None:
    banner = "Visit the help centre for shipping details and service updates. " * 100
    body = f"<h1>{banner}</h1><main id='app'></main><script src='/app.js'></script>"
    router, source = app(paths, reply(body))
    env, result = asyncio.run(router.fetch(URL))
    assert result.status != "ok"
    assert env["extraction"]["kind"] == "unknown"
    assert source.calls == [URL]


@pytest.mark.parametrize(
    ("hint", "marked", "status"),
    [
        ("", False, "partial"),
        ("parts", False, "ok"),
        ("old-id", False, "partial"),
        ("old-id", True, "ok"),
    ],
)
def test_t7_file_hint(paths: Paths, hint: str, marked: bool, status: str) -> None:
    markup = f'<section id="parts">{FILE}</section>'
    if marked:
        markup = f"<table><caption>Files</caption><tr><td>{FILE}</td></tr></table>"
    router, source = app(
        paths, reply(f"<main><h1>Desk stand</h1><p>Likes: 12</p>{markup}</main>"), hint=hint
    )
    intent = extraction.Intent("resource", ("likes",))
    env, result = asyncio.run(router.fetch(URL, opts=chains.RequestOpts(intent=intent)))
    assert result.status == status
    assert len(result.attempts) == 1 and source.calls == [URL]
    fields = env["extraction"]["fields"]
    assert fields["likes"]["value"] == 12 and fields["licence"]["state"] == "missing"
    assert fields["files"]["state"] == ("present" if status == "ok" else "missing")


@pytest.mark.parametrize(
    "case", ["no progress", "response size limit", "changed evidence", "resolved"]
)
def test_t7_one_free_attempt(paths: Paths, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    final = MODEL
    if case in {"resolved", "changed evidence"}:
        final = final.replace("<tbody></tbody>", f"<tbody><tr><td>{FILE}</td></tr></tbody>")
        if case == "changed evidence":
            final = final.replace("Likes: 12", "Likes: 99")
    if case == "response size limit":
        monkeypatch.setattr(budget, "MAX_BYTES", 700)
        final += "x" * 1000
    page = ReplayPage(html(MODEL), html(final), 0.1)
    router, source = app(paths, reply(MODEL), browser(monkeypatch, page))
    opts = chains.RequestOpts(intent=extraction.Intent("resource", ("likes",)))
    env, result = asyncio.run(router.fetch(URL, opts=opts))
    assert source.calls == page.navigations == [URL]
    assert len(result.attempts) == 2 and result.credits == 0
    assert result.status == ("ok" if case == "resolved" else "partial")
    if case != "resolved":
        assert result.attempts[-1].reason == ("no progress" if case == "changed evidence" else case)
    fields = env["extraction"]["fields"]
    assert fields["likes"]["value"] == 12
    assert fields["files"]["state"] == ("present" if case == "resolved" else "missing")


def test_t7_cache_reuses_recovered_capture(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    final = MODEL.replace("<tbody></tbody>", f"<tbody><tr><td>{FILE}</td></tr></tbody>")
    page = ReplayPage(html(MODEL), html(final), 0.1)
    router, source = app(paths, reply(MODEL), browser(monkeypatch, page))
    assert router.chains
    router.cache = cache.Cache(paths.cache, router.chains)
    try:
        first, _ = asyncio.run(router.fetch(URL))
        second, hit = asyncio.run(router.fetch(URL))
        assert hit.from_cache and first["extraction"] == second["extraction"]
        assert source.calls == page.navigations == [URL]
    finally:
        router.cache.close()
