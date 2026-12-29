"""Amazon product and price requests name Amazon's front page as their Referer, not
Google. Scrapling adds the header itself, so the real HTTP engine sends each request
to a loopback server that records it; the answers come from the recorded fixtures."""

import asyncio
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest
import test_route_amazon as uk
from routefakes import Store

from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.routes.amazon import SLOT_PATH
from frankenweb.routes.base import Session

AMAZON = "https://www.amazon.co.uk/"
GOOGLE = "https://www.google.com/"
GREETING = uk.PAGE_1D.replace(">Hello, sign in<", ">Hello, Pat<")
OTHER = "https://shop.example.com/dp/B0GC4RH7HT"

type Seen = list[tuple[str, str]]  # (path, Referer) as the server received them


@pytest.fixture
def server() -> Iterator[tuple[str, Seen]]:
    seen: Seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_GET(self) -> None:
            seen.append((urlsplit(self.path).path, self.headers.get("Referer", "")))
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "0")
            self.end_headers()

    listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=listener.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{listener.server_port}", seen
    finally:
        listener.shutdown()
        listener.server_close()


class Wire(uk.Page):
    """Sends every request's options through the real engine, then answers it."""

    def __init__(self, base: str, redirect: str = "", html: str = uk.PAGE_1D) -> None:
        super().__init__(html)
        self.base = base
        self.redirect = redirect  # the first read of the product answers with this
        self.engine = HttpEngine(EngineContext("http", "0.5.1", {}))

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        parts = urlsplit(url)
        sent = await self.engine.fetch(f"{self.base}{parts.path}?{parts.query}", opts)
        assert sent.status == "ok"
        if url == OTHER:
            html = "<html><body><article>" + "A plain page. " * 200 + "</article></body></html>"
            return EngineReply("ok", 200, url, "text/html", html=html)
        if self.redirect and url == uk.URL_1D:
            location, self.redirect = self.redirect, ""
            return EngineReply("ok", 302, url, redirect_to=location)
        return await super().fetch(url, opts)


def read(wire: Wire, url: str = uk.URL_1D, signed_in: bool = False):
    runner = uk.runner(wire, FakeBrowser("patchright-stealth"))
    if signed_in:
        runner.sessions = Store({"amazon": Session("amazon", "logged_in", uk.COOKIES)})
    return asyncio.run(runner.run(url, 30))


@pytest.mark.parametrize("signed_in", [False, True], ids=["signed-out", "signed-in"])
def test_product_and_price_requests_send_amazons_referer(server, signed_in) -> None:
    base, seen = server
    wire = Wire(base, html=GREETING if signed_in else uk.PAGE_1D)
    result = read(wire, signed_in=signed_in)
    assert result.status == "ok" and result.step == "route:amazon-variants"
    assert [bool(o.cookies) for o in wire.opts] == [signed_in] * len(wire.opts)
    paths = [path for path, _ in seen]
    assert paths[0] == "/dp/B0GC4RH7HT" and SLOT_PATH in paths
    assert {referer for _, referer in seen} == {AMAZON}


def test_followed_hop_and_fallback_http_step_send_amazons_referer(server) -> None:
    base, seen = server
    # A signed-in hop onto the product's landing page, then off the product: the route
    # gives up and the chain's own http step reads the page.
    landing = "https://www.amazon.co.uk/clp/B0GC4RH7HT"

    class Elsewhere(Wire):
        async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
            reply = await super().fetch(url, opts)
            if url == landing:
                return EngineReply("ok", 302, url, redirect_to="/b?node=1")
            return reply

    result = read(Elsewhere(base, redirect=landing), signed_in=True)
    assert [(a.step, a.outcome) for a in result.attempts][:2] == [
        ("route:amazon-variants", "error"),
        ("http", "ok"),
    ]
    assert [path for path, _ in seen][:3] == [
        "/dp/B0GC4RH7HT",
        "/clp/B0GC4RH7HT",
        "/dp/B0GC4RH7HT",
    ]
    assert {referer for _, referer in seen} == {AMAZON}


def test_another_site_keeps_the_engines_referer(server) -> None:
    base, seen = server
    result = read(Wire(base), OTHER)
    assert result.status == "ok" and result.step == "http"
    assert seen == [("/dp/B0GC4RH7HT", GOOGLE)]
