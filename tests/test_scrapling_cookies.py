"""The http engine sends a session's cookies only to the cookie's own host, through
curl's jar: not to another host, not after a redirect. Loopback only."""

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from frankenweb.engines.base import EngineContext, FetchOpts
from frankenweb.engines.scrapling import HttpEngine, cookie_jar

VALUE = "canary-jar-value-91c2"


def server(seen: list, redirect_to: str = ""):
    class H(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_GET(self) -> None:
            seen.append(self.headers.get("Cookie", ""))
            if redirect_to and self.path == "/go":
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"<html><body>hello</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True).start()
    return s


def test_cookies_stay_on_their_host_across_a_redirect():
    other_seen: list[str] = []
    other = server(other_seen)
    mine_seen: list[str] = []
    # The cookie belongs to "localhost"; the redirect goes to 127.0.0.1, another host.
    mine = server(mine_seen, redirect_to=f"http://127.0.0.1:{other.server_address[1]}/x")
    try:
        engine = HttpEngine(EngineContext("http", "0.5.1", {}))
        jar = [{"name": "sid", "value": VALUE, "domain": "localhost", "path": "/"}]
        port = mine.server_address[1]
        reply = asyncio.run(
            engine.fetch(f"http://localhost:{port}/go", FetchOpts(timeout_s=5, cookies=jar))
        )
        assert reply.status == "ok"
        assert mine_seen == [f"sid={VALUE}"]
        assert other_seen == [""]
        direct = asyncio.run(
            engine.fetch(
                f"http://127.0.0.1:{other.server_address[1]}/", FetchOpts(timeout_s=5, cookies=jar)
            )
        )
        assert direct.status == "ok" and other_seen[-1] == ""
    finally:
        for s in (mine, other):
            s.shutdown()
            s.server_close()


def test_large_raw_download_is_rejected_from_headers() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "125000000")
            self.end_headers()
            # A client that tries to read the body will get a short transfer.

    listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=listener.serve_forever, args=(0.02,), daemon=True).start()
    try:
        engine = HttpEngine(EngineContext("http", "0.5.1"))
        reply = asyncio.run(
            engine.fetch(
                f"http://127.0.0.1:{listener.server_port}/",
                FetchOpts(
                    max_bytes=100_000_000,
                    follow_redirects=False,
                    want=frozenset({"raw"}),
                ),
            )
        )
        assert reply.status == "too_large"
        assert reply.content_length == 125_000_000
        assert reply.raw is None
    finally:
        listener.shutdown()
        listener.server_close()


def test_explicit_app_identity_and_bearer_are_sent_without_following_redirects() -> None:
    seen: list[tuple[str, str | None, str | None, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(
                (
                    self.path,
                    self.headers.get("User-Agent"),
                    self.headers.get("Authorization"),
                    self.headers.get("Sec-CH-UA"),
                )
            )
            self.send_response(302)
            self.send_header("Location", "/unexpected")
            self.send_header("Content-Length", "0")
            self.end_headers()

    listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=listener.serve_forever, args=(0.02,), daemon=True).start()
    try:
        engine = HttpEngine(EngineContext("http", "0.5.1"))
        reply = asyncio.run(
            engine.fetch(
                f"http://127.0.0.1:{listener.server_port}/thing",
                FetchOpts(
                    want=frozenset({"raw"}),
                    bearer_token="test-token",
                    user_agent="frankenweb/test",
                ),
            )
        )
        assert reply.http_status == 302
        assert seen == [("/thing", "frankenweb/test", "Bearer test-token", None)]
    finally:
        listener.shutdown()
        listener.server_close()


def test_http_drops_expired_cookies_but_keeps_session_cookies() -> None:
    seen: list[str] = []
    listener = server(seen)
    try:
        engine = HttpEngine(EngineContext("http", "0.5.1"))
        jar = [
            {"name": name, "value": VALUE, "domain": "localhost", "expires": expires}
            for name, expires in (("old", 1), ("live", -1))
        ]
        url = f"http://localhost:{listener.server_port}/"
        assert asyncio.run(engine.fetch(url, FetchOpts(cookies=jar))).status == "ok"
        assert seen == [f"live={VALUE}"]
    finally:
        listener.shutdown()
        listener.server_close()


def test_cookie_prefixes_never_change_origin() -> None:
    scope = {"value": VALUE, "domain": "shop.example", "secure": True}
    expiry = int(time.time()) + 60
    jar = cookie_jar(
        [
            dict(scope, name="__Host-id"),
            dict(scope, name="__Host-domain", domain=".shop.example"),
            dict(scope, name="__Host-path", path="/shop"),
            dict(scope, name="__Host-insecure", secure=False),
            dict(scope, name="__Secure-insecure", secure=False),
            dict(scope, name="__Secure-id", domain=".shop.example", path="/shop", expires=expiry),
            dict(scope, name="missing", domain=""),
        ]
    )
    entries = {entry.name: entry for entry in jar.jar}
    assert set(entries) == {"__Host-id", "__Secure-id"}
    host, shared = entries["__Host-id"], entries["__Secure-id"]
    assert host.domain == "shop.example" and not host.domain_specified
    assert host.path == "/" and host.secure and host.expires is None
    assert shared.domain == ".shop.example" and shared.domain_specified
    assert shared.path == "/shop" and shared.secure and shared.expires == expiry - 1


def test_cookie_scope_on_every_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    from curl_cffi import CurlOpt
    from curl_cffi.requests import AsyncSession

    seen: list[set[str]] = []
    expiry = 0

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:
            seen.append({p.partition("=")[0] for p in self.headers.get("Cookie", "").split("; ")})
            if self.path == "/item/start":
                target = f"http://child.shop.example:{listener.server_port}/item/child"
            elif self.path == "/item/child":
                target = "/items"
            elif self.path == "/items":
                time.sleep(max(0, expiry + 0.1 - time.time()))
                target = f"http://shop.example:{listener.server_port}/item/end"
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html>done</html>")
                return
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=listener.serve_forever, args=(0.02,), daemon=True).start()
    original = AsyncSession.__init__

    def local(self: Any, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        self.curl_options[CurlOpt.RESOLVE] = [
            f"{h}:{listener.server_port}:127.0.0.1".encode()
            for h in ("shop.example", "child.shop.example")
        ]

    monkeypatch.setattr(AsyncSession, "__init__", local)
    try:
        engine = HttpEngine(EngineContext("http", "0.5.1"))
        url = f"http://shop.example:{listener.server_port}/item/start"
        expiry = int(time.time()) + 2
        common = {"value": VALUE, "domain": ".shop.example"}
        cookies = [
            dict(common, name="host", domain="shop.example"),
            dict(common, name="domain"),
            dict(common, name="temporary", expires=expiry),
            dict(common, name="item", path="/item"),
            dict(common, name="secure", secure=True),
        ]
        reply = asyncio.run(engine.fetch(url, FetchOpts(timeout_s=8, cookies=cookies)))
        assert reply.status == "ok"
        assert seen == [
            {"host", "domain", "temporary", "item"},
            {"domain", "temporary", "item"},
            {"domain", "temporary"},
            {"host", "domain", "item"},
        ]
    finally:
        listener.shutdown()
        listener.server_close()


def test_route_may_disable_redirects_even_with_a_valid_cookie() -> None:
    seen: list[str] = []
    listener = server(seen, redirect_to="/other")
    try:
        engine = HttpEngine(EngineContext("http", "0.5.1"))
        url = f"http://localhost:{listener.server_port}/go"
        cookies = [{"name": "sid", "value": VALUE, "domain": "localhost", "path": "/go"}]
        opts = FetchOpts(timeout_s=5, cookies=cookies, follow_redirects=False)
        reply = asyncio.run(engine.fetch(url, opts))
        assert reply.http_status == 302 and seen == [f"sid={VALUE}"]
    finally:
        listener.shutdown()
        listener.server_close()
