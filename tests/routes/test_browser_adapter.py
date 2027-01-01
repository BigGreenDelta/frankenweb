"""The Playwright and Patchright BrowserProviders against a fake driver: no browser starts."""

import asyncio
import json
import time
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from public_app import authenticated
from starlette.testclient import TestClient
from test_mcp_settings_discovery import initialize
from test_payloads import CSV, CSV_URL, doc
from test_payloads import URL as CATALOGUE
from test_recovery import app, reply
from test_web_mcp import HEAD, events

from frankenweb import cache, judge
from frankenweb.engines import _browser
from frankenweb.engines.base import (
    BrowserOpts,
    Cookies,
    EngineContext,
    EngineReply,
    PageWait,
    ResponseMatch,
)
from frankenweb.engines.patchright import PatchrightBrowser
from frankenweb.engines.playwright import PlaywrightBrowser
from frankenweb.paths import Paths

URL = "https://shop.test/item/1.html"


class Response:
    def __init__(
        self,
        url: str,
        status: int = 200,
        ctype: str = "application/json",
        body: bytes = b"{}",
        fail: bool = False,
    ) -> None:
        self.url, self.status, self.headers = url, status, {"content-type": ctype}
        self._body, self._fail = body, fail
        self.request = SimpleNamespace(method="GET", resource_type="fetch")
        self.reads = 0

    async def body(self) -> bytes:
        self.reads += 1
        if self._fail:
            raise RuntimeError("no body for a redirect")
        return self._body


class Route:
    def __init__(self, kind: str, log: list) -> None:
        self.request = SimpleNamespace(resource_type=kind)
        self.log = log

    async def abort(self) -> None:
        self.log.append(("abort", self.request.resource_type))

    async def continue_(self) -> None:
        self.log.append(("continue", self.request.resource_type))


class Page:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.context = ctx
        self.url = ""
        self.main_frame = object()
        self.handlers: list = []
        self.requests: dict[str, Callable] = {}
        self.ready: list = []
        self.waits: list = []

    def on(self, event: str, cb) -> None:
        if event.startswith("request"):
            self.requests[event] = cb
            return
        if event == "domcontentloaded":
            self.ready.append(cb)
            return
        assert event == "response"
        self.handlers.append(cb)

    async def goto(self, url, wait_until, timeout):
        plan = self.ctx.browser.plan
        if plan.get("goto_error"):
            raise plan["goto_error"]
        assert wait_until == "domcontentloaded"
        self.url = plan.get("final", url)
        for kind in plan.get("requests", []):
            gate = self.ctx.gate
            if gate is not None:
                await gate(Route(kind, self.ctx.browser.log))
        for delay, resp in plan.get("responses", []):
            asyncio.get_running_loop().call_later(
                delay, lambda r=resp: [h(r) for h in self.handlers]
            )
        status = plan.get("status", 200)
        response = SimpleNamespace(
            status=status, url=self.url, headers={"content-type": "text/html; charset=utf-8"}
        )
        if plan.get("already_navigated"):
            self.url = plan["client_redirect"]
        return response

    async def wait_for_url(self, predicate, wait_until, timeout):
        assert wait_until == "commit"
        assert 0 < timeout <= _browser.REDIRECT_SETTLE_S * 1000
        self.waits.append(("redirect", None))
        destination = self.ctx.browser.plan.get("client_redirect")
        if destination is None:
            raise TimeoutError
        assert not predicate(self.url + "#section")
        assert predicate(destination)
        self.url = destination
        response = Response(destination, self.ctx.browser.plan.get("redirect_status", 200))
        response.request = SimpleNamespace(resource_type="document", frame=self.main_frame)
        for handler in self.handlers:
            handler(response)

    async def wait_for_load_state(self, state, timeout):
        self.waits.append(("load", state))

    async def wait_for_selector(self, selector, timeout):
        self.waits.append(("selector", selector))

    async def wait_for_function(self, js, arg, timeout):
        self.waits.append(("text", arg))

    async def wait_for_timeout(self, ms):
        self.waits.append(("ms", ms))

    async def content(self) -> str:
        if self.url == self.ctx.browser.plan.get("client_redirect"):
            return "<html><body>Redirected page</body></html>"
        hint = self.ctx.browser.plan.get("navigation_hint", "")
        return "<html>" + hint + "<body>" + "x" * 100 + "</body></html>"


class Context:
    def __init__(self, browser: Browser, kw: dict) -> None:
        self.browser, self.kw = browser, kw
        self.jar: Cookies = list(browser.plan.get("initial_cookies", []))
        self.cookie_reads: list[str | None] = []
        self.gate = None
        self.closed = False
        self.opened: Page | None = None

    @property
    def page(self) -> Page:
        assert self.opened is not None
        return self.opened

    async def add_cookies(self, cookies) -> None:
        self.jar = list(cookies)

    async def cookies(self, url: str | None = None) -> list[dict]:
        self.cookie_reads.append(url)
        return self.jar

    async def route(self, pattern, handler) -> None:
        assert pattern == "**/*"
        self.gate = handler

    async def new_page(self) -> Page:
        self.opened = Page(self)
        return self.opened

    async def close(self) -> None:
        self.closed = True


class Browser:
    version = "141.0.7390.37"

    def __init__(self, plan: dict) -> None:
        self.plan = plan
        self.contexts: list[Context] = []
        self.log: list = []
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    async def new_context(self, **kw) -> Context:
        ctx = Context(self, kw)
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        self.closed = True


class Driver:
    def __init__(self, api: Api) -> None:
        self.api = api
        self.chromium = self
        self.stopped = False

    async def launch(self, **kw):
        self.api.launches.append(kw)
        if self.api.launch_error is not None:
            raise self.api.launch_error
        self.api.launched = Browser(self.api.plan)
        return self.api.launched

    async def stop(self) -> None:
        self.stopped = True


class Api:
    TimeoutError = TimeoutError

    def __init__(self, plan: dict | None = None) -> None:
        self.plan = plan or {}
        self.launches: list[dict] = []
        self.launch_error: Exception | None = None
        self.launched: Browser | None = None
        self.started: Driver | None = None

    @property
    def browser(self) -> Browser:
        assert self.launched is not None
        return self.launched

    @property
    def driver(self) -> Driver:
        assert self.started is not None
        return self.started

    def async_playwright(self):
        api = self

        class Starter:
            async def start(self) -> Driver:
                api.started = Driver(api)
                return api.started

        return Starter()


def engine(api: Api, cls=PatchrightBrowser):
    e = cls(EngineContext("patchright-stealth", "1.64.4"))
    e._api = lambda: api  # type: ignore[method-assign]
    return e


def run(e, opts: BrowserOpts, action=None):
    async def go():
        try:
            return await e.run_page(URL, opts, action)
        finally:
            await e.stop()

    return asyncio.run(go())


def test_shell_finishes_fetch_after_load(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api({"navigation_hint": "<article>Wait</article>"})

    async def load(page: Page, state: str, timeout: float) -> None:
        class Request:
            resource_type = "fetch"
            url = URL + "/data"

        request = Request()
        if "request" in page.requests:
            page.requests["request"](request)
            loop = asyncio.get_running_loop()
            loop.call_later(0.01, page.requests["requestfinished"], request)
            loop.call_later(0.02, api.plan.update, {"navigation_hint": "<article>Guide</article>"})

    monkeypatch.setattr(Page, "wait_for_load_state", load)
    reply = run(engine(api), BrowserOpts(redirect_probe=judge.may_wait_for_redirect))
    assert "<article>Guide</article>" in reply.html


def test_shell_that_fetches_then_leaves_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    target = "https://shop.test/notice"
    api = Api(
        {
            "client_redirect": target,
            "navigation_hint": "<script>location.replace('/notice')</script>",
        }
    )
    leaving = False
    content = Page.content

    async def load(page: Page, state: str, timeout: float) -> None:
        class Request:
            resource_type = "fetch"
            url = URL + "/me"

        request = Request()

        def leave() -> None:
            nonlocal leaving
            leaving = True
            page.requests["requestfinished"](request)

        if page.url == URL:
            page.requests["request"](request)
            asyncio.get_running_loop().call_later(0.01, leave)

    async def read(page: Page) -> str:
        if leaving and page.url == URL:
            raise RuntimeError("the page is navigating")
        return await content(page)

    monkeypatch.setattr(Page, "wait_for_load_state", load)
    monkeypatch.setattr(Page, "content", read)
    reply = run(engine(api), BrowserOpts(redirect_probe=judge.may_wait_for_redirect))
    assert (reply.status, reply.final_url) == ("ok", target)
    assert "Redirected page" in reply.html


def test_fetch_that_clears_the_text_keeps_the_settled_page(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api({"navigation_hint": "<main>Story text</main>"})
    monkeypatch.setattr(Page, "wait_for_load_state", fetch_then_navigate)
    content = Page.content

    async def read(page: Page) -> str:
        cleared = api.plan["navigation_hint"] == "Redirecting"
        return "<body>Log in</body>" if cleared else await content(page)

    monkeypatch.setattr(Page, "content", read)
    reply = run(engine(api), BrowserOpts(redirect_probe=judge.may_wait_for_redirect))
    assert "Story" in reply.html


@pytest.mark.parametrize(
    "later",
    [
        "<nav>All departments and store locations</nav><main>Log in</main>",
        "<main>" + "£" * 70 + "</main>",  # Within the character limit, over the byte limit.
    ],
    ids=["longer-menu", "over-byte-limit"],
)
def test_refresh_keeps_the_readable_snapshot(monkeypatch: pytest.MonkeyPatch, later: str) -> None:
    api = Api()
    products = "<main id=app>Desk lamp and floor lamp</main>"

    async def read(page: Page) -> str:
        return later if api.plan.get("navigation_hint") == "Redirecting" else products

    monkeypatch.setattr(Page, "wait_for_load_state", fetch_then_navigate)
    monkeypatch.setattr(Page, "content", read)
    reply = run(engine(api), BrowserOpts(max_bytes=128, redirect_probe=judge.may_wait_for_redirect))
    assert reply.status == "ok" and reply.html == products


def test_refresh_comparison_error_keeps_the_settled_page(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api({"navigation_hint": "<main>Story</main>"})
    compared = []

    def unreadable(html: str, url: str) -> int:
        compared.append(html)
        raise AttributeError

    monkeypatch.setattr(Page, "wait_for_load_state", fetch_then_navigate)
    monkeypatch.setattr(_browser, "_readable_chars", unreadable)
    reply = run(engine(api), BrowserOpts(redirect_probe=judge.may_wait_for_redirect))
    assert compared and "Redirecting" in compared[0]
    assert (reply.status, reply.http_status, reply.final_url) == ("ok", 200, URL)
    assert "<main>Story</main>" in reply.html


def test_payload_after_the_page_settled_does_not_hold_it(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stalled(Response):
        async def body(self) -> bytes:
            await asyncio.Event().wait()
            return b""

    late = Stalled("https://shop.test/data.json")
    late.headers |= {"content-length": "9", "cache-control": "public"}
    api = Api({"responses": [(0.05, late)]})

    async def load(page: Page, state: str, timeout: float) -> None:
        class Request:
            resource_type = "fetch"
            url = URL + "/data"

        page.requests["request"](Request())

    monkeypatch.setattr(Page, "wait_for_load_state", load)
    monkeypatch.setattr(_browser, "SHELL_FETCH_S", 0.3)
    opts = BrowserOpts(
        timeout_s=1, public_payloads=True, redirect_probe=judge.may_wait_for_redirect
    )
    assert run(engine(api), opts).status == "ok"


async def fetch_then_navigate(page: Page, state: str, timeout: float) -> None:
    class Request:
        resource_type = "fetch"
        url = URL + "/data"

    request = Request()

    def leave() -> None:
        page.requests["requestfinished"](request)
        page.ctx.browser.plan["navigation_hint"] = "Redirecting"

    if page.url == URL:
        page.requests["request"](request)
        asyncio.get_running_loop().call_soon(leave)


def test_stalled_navigation_after_fetch_keeps_story(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api({"navigation_hint": "<main>Story</main><script>location.href='/hang'</script>"})
    content = Page.content

    async def read(page: Page) -> str:
        if api.plan["navigation_hint"] == "Redirecting":
            await asyncio.Event().wait()  # Navigation started but no headers arrived.
        return await content(page)

    monkeypatch.setattr(Page, "wait_for_load_state", fetch_then_navigate)
    monkeypatch.setattr(Page, "content", read)
    reply = run(engine(api), BrowserOpts(timeout_s=0.6, redirect_probe=judge.may_wait_for_redirect))
    assert reply.status == "ok" and "Story" in reply.html


def test_fetch_removing_redirect_script_keeps_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    target = "https://shop.test/blocked"
    api = Api(
        {
            "navigation_hint": "<script>setTimeout(()=>location.replace('/blocked'),300)</script>",
            "client_redirect": target,
            "redirect_status": 403,
        }
    )
    monkeypatch.setattr(Page, "wait_for_load_state", fetch_then_navigate)
    reply = run(engine(api), BrowserOpts(redirect_probe=judge.may_wait_for_redirect))
    assert (reply.status, reply.http_status, reply.final_url) == ("blocked", 403, target)


@pytest.mark.parametrize(
    ("target", "status", "accepted", "already_navigated"),
    [
        ("https://shop.test/notice", 200, True, False),
        ("https://shop.test/missing", 404, True, False),
        ("https://other.test/notice", 200, False, False),
        ("https://other.test/notice", 200, True, True),
        (None, 200, False, False),
    ],
)
def test_shell_redirect_wait(
    target: str | None, status: int, accepted: bool, already_navigated: bool
) -> None:
    api = Api(
        {
            "client_redirect": target,
            "redirect_status": status,
            "already_navigated": already_navigated,
            "navigation_hint": "<script>location.replace('/notice')</script>",
        }
    )
    reply = run(engine(api), BrowserOpts(redirect_probe=judge.may_wait_for_redirect))
    assert reply.final_url == (target if accepted else URL)
    assert reply.http_status == (status if accepted else 200)
    assert ("Redirected page" in reply.html) is accepted
    assert (("redirect", None) in api.browser.contexts[0].page.waits) is not already_navigated


@pytest.mark.parametrize(
    ("hint", "waits"),
    [
        ("", False),
        ('<script src="/app.js"></script>', False),
        ("<script>if (location.href === '/notice') openMenu()</script>", False),
        ("<script>location = '/notice'</script>", True),
        ("<script>window.location.href = '/notice'</script>", True),
        ("<script>history.pushState({}, '', '/notice')</script>", True),
        ("<script>history.replaceState({}, '', '/notice')</script>", True),
        ("""<meta content="1;url=/notice" HTTP-EQUIV='Refresh'>""", True),
    ],
)
def test_shell_redirect_requires_navigation_hint(hint: str, waits: bool) -> None:
    api = Api({"navigation_hint": hint})
    reply = run(engine(api), BrowserOpts(redirect_probe=judge.may_wait_for_redirect))
    assert reply.status == "ok"
    assert (("redirect", None) in api.browser.contexts[0].page.waits) is waits


@pytest.mark.parametrize(
    ("delay", "status", "expected"),
    [(0, 200, 200), (0.01, 200, 200), (0.01, 401, 401), (None, 200, 401)],
)
def test_public_page_reloads_itself(
    monkeypatch: pytest.MonkeyPatch, delay: float | None, status: int, expected: int
) -> None:
    monkeypatch.setattr(_browser, "LOAD_SETTLE_S", 0.1)
    api = Api({"status": 401, "navigation_hint": '<script src="/start.js"></script>'})

    settled = False

    async def settle(page: Page, state: str, timeout: float) -> None:
        nonlocal settled
        if settled:
            return
        settled = True

        def reload_page() -> None:
            response = Response(URL, status, "text/html")
            response.request = SimpleNamespace(resource_type="document", frame=page.main_frame)
            for handler in page.handlers:
                handler(response)
            api.plan["client_redirect"] = URL
            for ready in page.ready:
                ready()

        if delay == 0:
            reload_page()
        elif delay is not None:
            asyncio.get_running_loop().call_later(delay, reload_page)
        else:
            for handler in page.handlers:
                handler(Response(URL))

    monkeypatch.setattr(Page, "wait_for_load_state", settle)
    reply = run(engine(api), BrowserOpts(public_payloads=True))
    assert reply.http_status == expected
    assert reply.status == ("ok" if expected == 200 else "blocked")
    assert ("Redirected page" in reply.html) is (delay is not None)


@pytest.mark.parametrize(
    ("destination", "redirect", "expected"),
    [
        (URL + "/story", 301, 200),
        (URL + "/story/", 301, 200),
        (URL + "/", 301, 401),
        (URL + "/login/", 301, 401),
        (URL + "/story", 308, 200),
        (URL + "/story", None, 401),
        (URL + "/story", 302, 401),
        ("https://shop.test/login", 301, 401),
        (URL + "/sign-in", 301, 401),
        (URL + "/login?return_to=/", 301, 401),
        (URL + "2/story", 301, 401),
        ("https://other.test/item/1.html/story", 301, 401),
    ],
)
def test_public_reload_redirect(
    monkeypatch: pytest.MonkeyPatch, destination: str, redirect: int | None, expected: int
) -> None:
    reply = _public_reload(monkeypatch, destination, redirect, destination)
    assert reply.http_status == expected
    assert reply.status == ("ok" if expected == 200 else "blocked")
    if expected == 200:
        assert reply.final_url == destination
        assert "Redirected page" in reply.html


@pytest.mark.parametrize(("destination", "redirect"), [(URL, None), (URL + "/story", 301)])
def test_public_reload_replace_state_during_settle(
    monkeypatch: pytest.MonkeyPatch, destination: str, redirect: int | None
) -> None:
    final_url = destination + "?ref=1"
    reply = _public_reload(monkeypatch, destination, redirect, final_url)
    assert (reply.status, reply.http_status) == ("ok", 200)
    assert reply.final_url == final_url
    assert "Redirected page" in reply.html


def _public_reload(
    monkeypatch: pytest.MonkeyPatch, destination: str, redirect: int | None, final_url: str
) -> EngineReply:
    api = Api({"status": 401, "client_redirect": final_url})

    async def previous_response() -> SimpleNamespace:
        return SimpleNamespace(status=redirect)

    async def load(page: Page, state: str, timeout: float) -> None:
        if page.waits:
            # history.replaceState can change the URL without loading a new document.
            page.url = final_url
            return
        page.waits.append(("load", state))
        page.url = destination
        previous = SimpleNamespace(url=URL, redirected_from=None, response=previous_response)
        response = Response(destination, 200, "text/html")
        response.request = SimpleNamespace(
            resource_type="document",
            frame=page.main_frame,
            redirected_from=previous if redirect else None,
        )
        for handler in page.handlers:
            handler(response)
        for ready in page.ready:
            ready()

    monkeypatch.setattr(Page, "wait_for_load_state", load)
    return run(engine(api), BrowserOpts(public_payloads=True))


def show_document(page: Page, status: int) -> None:
    response = Response(URL, status, "text/html")
    response.request = SimpleNamespace(resource_type="document", frame=page.main_frame)
    for handler in page.handlers:
        handler(response)
    for ready in page.ready:
        ready()


@pytest.mark.parametrize(
    ("status", "disposition"), [(204, ""), (205, ""), (200, "attachment"), (200, "Attachment")]
)
def test_reload_keeps_article_when_navigation_does_not_commit(
    monkeypatch: pytest.MonkeyPatch, status: int, disposition: str
) -> None:
    api = Api({"status": 401})

    async def load(page: Page, state: str, timeout: float) -> None:
        if not page.waits:
            show_document(page, 200)
            api.plan["client_redirect"] = URL
        else:
            response = Response(URL, status)
            response.headers["content-disposition"] = disposition
            response.request = SimpleNamespace(resource_type="document", frame=page.main_frame)
            for handler in page.handlers:
                handler(response)
        page.waits.append(("load", state))

    monkeypatch.setattr(Page, "wait_for_load_state", load)
    reply = run(engine(api), BrowserOpts(public_payloads=True, timeout_s=0.3))
    assert (reply.status, reply.http_status) == ("ok", 200)
    assert "Redirected page" in reply.html


def test_reload_during_snapshot_keeps_denial_status(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api({"status": 401})
    monkeypatch.setattr(_browser, "POLL_S", 0)

    async def load(page: Page, state: str, timeout: float) -> None:
        if not page.waits:
            show_document(page, 200)
        page.waits.append(("load", state))

    async def content(page: Page) -> str:
        # The intermediate 200 reloads again while the snapshot is in flight.
        if not api.plan.get("denied"):
            api.plan["denied"] = True
            show_document(page, 403)
        return "<body>DENIED 403</body>"

    monkeypatch.setattr(Page, "wait_for_load_state", load)
    monkeypatch.setattr(Page, "content", content)
    reply = run(engine(api), BrowserOpts(public_payloads=True))
    assert (reply.status, reply.http_status) == ("blocked", 403)
    assert "DENIED 403" in reply.html


def test_reloaded_article_waits_for_async_script(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api({"status": 401})
    article = "<p>Opening paragraph</p>"

    async def load(page: Page, state: str, timeout: float) -> None:
        nonlocal article
        if not page.waits:
            show_document(page, 200)
        else:
            # The async script finishes between DOMContentLoaded and load.
            article += "<p>Main article text</p>"
        page.waits.append(("load", state))

    async def content(page: Page) -> str:
        return article

    monkeypatch.setattr(Page, "wait_for_load_state", load)
    monkeypatch.setattr(Page, "content", content)
    reply = run(engine(api), BrowserOpts(public_payloads=True, wait=PageWait(ms=10)))
    assert (reply.status, reply.http_status) == ("ok", 200)
    assert "Main article text" in reply.html
    assert api.browser.contexts[0].page.waits[-2:] == [("load", "load"), ("ms", 10)]


def test_passive_public_payload_capture() -> None:
    csv = Response(
        "https://shop.test/data/parts.csv", ctype="text/csv", body=b"Part,Width\nBase,80"
    )
    binary = Response("https://shop.test/files/part.zip", ctype="application/zip", body=b"opaque")
    private = Response("https://shop.test/data/other.csv", ctype="text/csv", body=b"unlisted")
    signed = Response("https://shop.test/files/extra.csv?signature=example", ctype="text/csv")
    for response in (csv, binary, signed):
        response.headers.update(
            {
                "cache-control": "public, max-age=60",
                "content-length": str(len(response._body)),
            }
        )
    api = Api({"responses": [(0, response) for response in (csv, binary, private, signed)]})

    async def settled(page: Page) -> None:
        await asyncio.sleep(0.01)

    reply = run(engine(api), BrowserOpts(public_payloads=True), settled)
    assert reply.status == "ok"
    assert [(c.url, c.body, c.public, c.size) for c in reply.captured] == [
        (csv.url, csv._body, True, len(csv._body)),
        (binary.url, b"", True, len(binary._body)),
    ]
    assert [csv.reads, binary.reads, private.reads, signed.reads] == [1, 0, 0, 0]


def test_t5_public_browser_capture_and_mcp_session_delete(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = []
    for url, headers in [
        (CSV_URL, {"cache-control": "public, max-age=60", "vary": "Accept-Encoding"}),
        (CSV_URL + "-unset", {}),
        (CSV_URL + "-restricted", {"cache-control": "public, private"}),
        (CSV_URL + "-varied", {"cache-control": "public", "vary": "Cookie"}),
        (CSV_URL + "-cookied", {"cache-control": "public", "set-cookie": "fixture=synthetic"}),
    ]:
        response = Response(url, ctype="text/csv", body=CSV)
        response.headers.update(headers | {"content-length": str(len(CSV))})
        responses.append(response)
    api = Api()
    links = "".join(f'<a href="/files/part-{i}.zip">Part {i}</a>' for i in range(20))

    async def catalogue(self: Page) -> str:
        return (
            "<main><h1>Garden parts</h1><p>"
            + "The base attaches to the arm. " * 170
            + "</p>"
            + links * 2
            + '<img src="/tracking-pixel.png"><script src="/app.js"></script></main>'
        )

    async def settle(self: Page, state: str, timeout: float) -> None:
        assert state == "load" and timeout > 0
        for handler in self.handlers:
            for response in responses:
                handler(response)

    monkeypatch.setattr(Page, "content", catalogue)
    monkeypatch.setattr(Page, "wait_for_load_state", settle)
    browser = engine(api)
    shell = '<div id="app"></div>' + '<script src="/app.js"></script>' * 30
    router, source = app(paths, reply(shell, CATALOGUE), browser)
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    try:
        with TestClient(authenticated(router), base_url="http://localhost", headers=HEAD) as web:

            def call(name: str, args: dict) -> dict:
                response = web.post(
                    "/mcp",
                    json=dict(
                        jsonrpc="2.0",
                        id=2,
                        method="tools/call",
                        params={"name": name, "arguments": args},
                    ),
                )
                result = events(response)[-1]["result"]
                assert not result["isError"]
                text = result["content"][0]["text"]
                assert len(text.encode()) <= 4096
                return doc(text)

            initialize(web)
            first_sid = web.headers["mcp-session-id"]
            output = call(
                "crawl", {"urls": [CATALOGUE], "format": "json", "max_response_bytes": 4096}
            )
            listing = output["available_on_request"]
            assert output["status"] == "ok"
            assert len(listing["items"]) == 5 and listing["omitted"] == 16
            assert len(json.dumps(listing).encode()) <= 1024
            assert [item["availability"] for item in listing["items"]] == ["observed"] + [
                "linked"
            ] * 4
            selection = {
                "result": listing["result"],
                "id": listing["items"][0]["id"],
                "format": "json",
            }
            picked = call("read_payload", selection)
            assert picked["payload"]["source"] == CSV_URL
            assert picked["blocks"][0]["rows"] == [["Base", "80"], ["Arm", "12"]]
            del web.headers["mcp-session-id"]
            initialize(web)
            second_sid = web.headers["mcp-session-id"]
            assert first_sid != second_sid
            assert call("read_payload", selection)["status"] == "blocked"
            other = call(
                "crawl",
                {"urls": [CATALOGUE], "format": "json", "max_response_bytes": 4096, "fresh": True},
            )["available_on_request"]
            removed = web.delete("/mcp", headers={"mcp-session-id": first_sid})
            assert removed.is_success
            assert listing["result"] not in router.payload_inventory.parents
            assert other["result"] in router.payload_inventory.parents
            assert call("read_payload", selection)["status"] == "blocked"
            assert (
                call(
                    "read_payload",
                    selection | {"result": other["result"], "id": other["items"][0]["id"]},
                )["status"]
                == "ok"
            )
            assert [response.reads for response in responses] == [2, 0, 0, 0, 0]
            assert source.calls == [CATALOGUE, CATALOGUE]
            assert len(api.browser.contexts) == 2
    finally:
        router.cache.close()


def test_recovery_budget_includes_passive_bytes_and_both_snapshots() -> None:
    body = b"Tree,Count\n" + b"orchard,12\n" * 7
    response = Response("https://shop.test/data/orchard.csv", ctype="text/csv", body=body)
    response.headers.update(
        {"cache-control": "public, max-age=60", "content-length": str(len(body))}
    )
    api = Api({"responses": [(0, response)]})

    async def settled(page: Page) -> None:
        await asyncio.sleep(0.01)

    async def probe(markup: str, url: str, captured: tuple, timeout: float) -> bool:
        assert url == URL and timeout > 0
        assert [capture.body for capture in captured] == [body]
        assert len(markup.encode()) + len(body) <= 300
        assert 2 * len(markup.encode()) + len(body) > 300
        return True

    opts = BrowserOpts(
        public_payloads=True,
        recovery_selector="table td",
        recovery_probe=probe,
        max_bytes=300,
    )
    reply = run(engine(api), opts, settled)
    assert reply.recovery_note == "response size limit"
    assert response.reads == 1


def test_context_settings_cookies_and_close():
    api = Api({"final": URL + "?redirected=1"})
    cookies = [
        {"name": "a", "value": "1", "domain": ".shop.test", "sameSite": "lax", "expires": -1},
        {"name": "stale", "value": "2", "domain": ".shop.test", "expires": 1},
        {
            "name": "b",
            "value": "2",
            "domain": ".shop.test",
            "sameSite": "Lax",
            "expires": 1e10,
            "extra": "x",
        },
        {"name": "c", "value": "3"},
    ]
    opts = BrowserOpts(timeout_s=5, cookies=cookies, proxy="http://us%40er:p%3Ass@proxy.test:8080")
    reply = run(engine(api), opts)
    assert reply.status == "ok" and reply.http_status == 200
    assert reply.final_url == URL + "?redirected=1" and reply.content_type.startswith("text/html")
    assert api.launches == [{"headless": True}]
    (ctx,) = api.browser.contexts
    assert ctx.kw["user_agent"].endswith("Chrome/141.0.0.0 Safari/537.36")
    assert ctx.kw["proxy"] == {
        "server": "http://proxy.test:8080",
        "username": "us@er",
        "password": "p:ss",
    }
    assert ctx.jar == [
        {"name": "a", "value": "1", "domain": ".shop.test", "path": "/"},
        {
            "name": "b",
            "value": "2",
            "domain": ".shop.test",
            "sameSite": "Lax",
            "expires": 1e10,
            "path": "/",
        },
    ]
    assert ctx.closed and api.browser.closed and api.driver.stopped
    assert ctx.page.waits == [("load", "load")]


@pytest.mark.parametrize("prepopulated", [False, True])
def test_observed_context_before_navigation(prepopulated: bool) -> None:
    cookies = [{"name": "a", "value": "1", "domain": ".shop.test", "path": "/"}]
    # Even a matching initial jar must be refused before add_cookies replaces it.
    api = Api({"initial_cookies": cookies if prepopulated else []})
    observations = []

    def observe(url: str, actual: Cookies) -> Callable[[EngineReply], None]:
        (ctx,) = api.browser.contexts
        observations.append((url, list(actual), ctx.page.url))
        return lambda reply: None

    reply = run(engine(api), BrowserOpts(cookies=cookies, observe=observe))
    (ctx,) = api.browser.contexts
    assert ctx.closed
    if prepopulated:
        assert reply.status == "failed" and reply.error == "ValueError"
        assert ctx.cookie_reads == [None] and ctx.opened is None and not observations
    else:
        assert reply.status == "ok" and ctx.page.url == URL
        assert ctx.cookie_reads == [None, URL]
        assert observations == [(URL, cookies, "")]


def test_page_wait_is_followed():
    api = Api()
    run(engine(api), BrowserOpts(timeout_s=5, wait=PageWait(selector="#x", text="Ready", ms=50)))
    assert api.browser.contexts[0].page.waits == [
        ("load", "load"),
        ("selector", "#x"),
        ("text", "Ready"),
        ("ms", 50.0),
    ]


def test_capture_waits_for_every_match_and_keeps_bodies():
    api = Api(
        {
            "responses": [
                (0.0, Response("https://shop.test/api/other", body=b"no")),
                (0.0, Response("https://shop.test/api/a?x=1", body=b'{"a": 1}' * 10)),
                (0.0, Response("https://shop.test/api/b", ctype="text/html", body=b"<p>")),
                (0.2, Response("https://shop.test/api/b", body=b'{"b": 2}')),
            ]
        }
    )
    opts = BrowserOpts(
        timeout_s=5,
        max_bytes=20,
        capture=(ResponseMatch("/api/a"), ResponseMatch("/api/b")),
        capture_ms=3000,
    )
    reply = run(engine(api), opts)
    assert [(c.url.rsplit("/", 1)[1], c.body) for c in reply.captured] == [
        ("a?x=1", (b'{"a": 1}' * 10)[:20]),
        ("b", b'{"b": 2}'),
    ]


@pytest.mark.parametrize(("count", "budget"), [(3, 100), (10, 8), (10, 7)])
def test_capture_bounds_pending_reads_and_total_bytes(
    monkeypatch: pytest.MonkeyPatch, count: int, budget: int
) -> None:
    monkeypatch.setattr(_browser, "MAX_CAPTURES", count)
    monkeypatch.setattr(_browser, "MAX_CAPTURE_BYTES", budget)
    reads: list[int] = []

    class Tracked(Response):
        async def body(self) -> bytes:
            reads.append(int(self.url.rsplit("/", 1)[1]))
            await asyncio.sleep(0)
            return b"data"

    responses = [Tracked(f"https://shop.test/api/{i}") for i in range(20)]
    responses[0].headers["content-length"] = "101"
    api = Api({"responses": [(0.0, r) for r in responses]})
    opts = BrowserOpts(
        timeout_s=2, capture=(ResponseMatch("/api/"), ResponseMatch("/missing")), capture_ms=5000
    )
    reply = run(engine(api), opts)
    assert reply.status == "ok"
    assert reads == [1, 2]
    assert [c.body for c in reply.captured] == [b"data"] * min(2, budget // 4)


def test_capture_any_returns_on_the_first_match():
    api = Api(
        {
            "responses": [
                (0.05, Response("https://shop.test/punish", ctype="text/html", body=b"slider"))
            ]
        }
    )
    opts = BrowserOpts(
        timeout_s=10,
        capture=(ResponseMatch("/pdp", ""), ResponseMatch("/punish", "")),
        capture_ms=5000,
        capture_any=True,
    )
    started = time.monotonic()
    reply = run(engine(api), opts)
    assert time.monotonic() - started < 2
    assert [c.body for c in reply.captured] == [b"slider"]


def test_capture_gives_up_after_capture_ms_and_keeps_failed_bodies_empty():
    api = Api({"responses": [(0.0, Response("https://shop.test/api/a", fail=True))]})
    opts = BrowserOpts(
        timeout_s=5,
        capture=(ResponseMatch("/api/a", ""), ResponseMatch("/api/b", "")),
        capture_ms=300,
    )
    started = time.monotonic()
    reply = run(engine(api), opts)
    assert 0.25 < time.monotonic() - started < 2
    assert [(c.status, c.body) for c in reply.captured] == [(200, b"")]


def test_skip_resources_aborts_only_those_kinds():
    api = Api({"requests": ["document", "image", "font", "xhr"]})
    run(engine(api), BrowserOpts(timeout_s=5, skip_resources=frozenset({"image", "font"})))
    assert api.browser.log == [
        ("continue", "document"),
        ("abort", "image"),
        ("abort", "font"),
        ("continue", "xhr"),
    ]
    api = Api({"requests": ["image"]})
    run(engine(api), BrowserOpts(timeout_s=5))
    assert api.browser.contexts[0].gate is None


def test_action_runs_on_the_page():
    api = Api()
    seen = []

    async def action(page):
        seen.append(await page.context.cookies())

    run(
        engine(api),
        BrowserOpts(timeout_s=5, cookies=[{"name": "a", "value": "1", "domain": "shop.test"}]),
        action,
    )
    assert seen == [[{"name": "a", "value": "1", "domain": "shop.test", "path": "/"}]]


@pytest.mark.parametrize(
    ("code", "status"), [(404, "not_found"), (403, "blocked"), (500, "failed"), (204, "ok")]
)
def test_status_mapping(code, status):
    reply = run(engine(Api({"status": code})), BrowserOpts(timeout_s=5))
    assert (reply.status, reply.http_status) == (status, code)


def test_errors_name_the_type_only_and_close_the_context():
    api = Api(
        {
            "goto_error": TimeoutError(
                "Timeout 30000ms exceeded navigating to https://shop.test/secret?token=x"
            )
        }
    )
    reply = run(engine(api), BrowserOpts(timeout_s=5))
    assert (reply.status, reply.error) == ("failed", "TimeoutError")
    assert "secret" not in repr(reply)
    assert api.browser.contexts[0].closed


def test_launch_failure_is_raised_and_shown_in_health_then_cleared():
    api = Api()
    api.launch_error = FileNotFoundError("/no/such/browser")
    e = engine(api)

    async def go():
        with pytest.raises(FileNotFoundError):
            await e.run_page(URL, BrowserOpts(timeout_s=5))
        bad = await e.health()
        api.launch_error = None
        reply = await e.run_page(URL, BrowserOpts(timeout_s=5))
        good = await e.health()
        await e.stop()
        return bad, reply, good

    bad, reply, good = asyncio.run(go())
    assert (bad.ok, bad.detail) == (False, "launch failed: FileNotFoundError")
    assert reply.status == "ok" and good.ok and good.detail == "running"
    assert len(api.launches) == 2


def test_one_browser_for_many_pages_and_a_relaunch_after_a_crash():
    api = Api()
    e = engine(api)

    async def go():
        await asyncio.gather(*(e.run_page(URL, BrowserOpts(timeout_s=5)) for _ in range(4)))
        first = api.browser
        first.closed = True  # the browser process died
        await e.run_page(URL, BrowserOpts(timeout_s=5))
        await e.stop()
        return first

    first = asyncio.run(go())
    assert len(first.contexts) == 4 and len(api.launches) == 2


def test_health_before_the_first_page_and_the_two_drivers():
    e = engine(Api())
    assert asyncio.run(e.health()).detail == "starts on first page"
    assert PlaywrightBrowser.module == "playwright" and PatchrightBrowser.module == "patchright"
    assert "stealth" in PatchrightBrowser.caps and "stealth" not in PlaywrightBrowser.caps
    for cls in (PlaywrightBrowser, PatchrightBrowser):
        real = cls(EngineContext("x", "1"))
        assert real._api().__name__ == f"{cls.module}.async_api"


def test_proxy_settings():
    assert _browser.proxy_settings(None) is None
    assert _browser.proxy_settings("socks5://proxy.test:1080") == {
        "server": "socks5://proxy.test:1080"
    }


def test_expired_deadline_never_disables_driver_timeouts() -> None:
    page = Page(Context(Browser({}), {}))
    with pytest.raises(TimeoutError):
        asyncio.run(
            engine(Api())._settle(page, PageWait(selector="#x", text="x"), time.monotonic() - 1)
        )
    assert not page.waits


def test_selector_timeout_caps_wait_and_fails_the_browser_step(monkeypatch) -> None:
    async def missing_selector(self: Page, selector: str, timeout: float) -> None:
        assert selector == "#missing"
        assert timeout == 5000
        raise TimeoutError

    monkeypatch.setattr(Page, "wait_for_selector", missing_selector)
    reply = run(
        engine(Api()),
        BrowserOpts(timeout_s=30, wait=PageWait(selector="#missing", selector_timeout_ms=5000)),
    )
    assert reply.status == "failed"
    assert reply.error == "TimeoutError"


def test_page_deadline_includes_action_and_closes_context() -> None:
    async def slow(page: Page) -> None:
        await asyncio.sleep(1)

    api = Api()
    reply = run(engine(api), BrowserOpts(timeout_s=0.02), slow)
    assert (reply.status, reply.error) == ("failed", "TimeoutError")
    assert api.browser.contexts[0].closed


def test_stalled_cleanup_cannot_extend_a_spent_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stuck(*args: object) -> None:
        await asyncio.Event().wait()

    async def go() -> None:
        monkeypatch.setattr(Context, "close", stuck)
        async with asyncio.timeout(1):
            reply = await engine(Api()).run_page(URL, BrowserOpts(timeout_s=0.01), stuck)
        assert reply.error == "TimeoutError"

    asyncio.run(go())


def test_capture_loop_stops_at_page_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(_browser, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(_browser.asyncio, "sleep", sleep)
    opts = BrowserOpts(timeout_s=1, capture=(ResponseMatch("/missing"),), capture_ms=20000)
    reply = run(engine(Api()), opts)
    assert now[0] == pytest.approx(2) and reply.error == "TimeoutError"


@pytest.mark.parametrize(
    ("status", "outcome"), [(200, "too_large"), (404, "not_found"), (410, "not_found")]
)
def test_browser_rejects_oversized_utf8_instead_of_clipping(
    status: int, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(self: Page) -> str:
        return "é" * 6

    monkeypatch.setattr(Page, "content", body)
    over = run(engine(Api({"status": status})), BrowserOpts(max_bytes=11))
    assert over.status == outcome and not over.html
    exact = run(engine(Api()), BrowserOpts(max_bytes=12))
    assert exact.status == "ok" and exact.html == "é" * 6
