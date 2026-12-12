"""The http engine sends a session's cookies only to the cookie's own host, through
curl's jar: not to another host, not after a redirect. Loopback only."""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from frankenweb.engines.base import EngineContext, FetchOpts
from frankenweb.engines.scrapling import HttpEngine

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
