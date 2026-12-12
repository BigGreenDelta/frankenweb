"""A loopback test site for the capability probe. Standard library only.

Routes:
  /             page with a delayed XHR that fills #late, and links to /second
  /second       plain second page
  /echo         JSON of the request: method, path, headers, cookies
  /set-cookie   sets srv_cookie=from-server, then shows the cookies it got
  /api/data     JSON used by the XHR, served after a delay
  /blank.png    tiny image the page loads (for interception and abort)
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_DELAY_S = 1.5

INDEX = """<!doctype html>
<html><head><title>probe index</title>
<style>
body{background:#fff;font:16px sans-serif}
#box{width:200px;height:120px;background:#c00}
</style>
</head><body>
<h1>Probe index</h1>
<div id="box"></div>
<p id="static">static text</p>
<p id="late">waiting</p>
<img id="img" src="/blank.png" alt="">
<a id="next" href="/second">second</a>
<script>
setTimeout(function () {
  var x = new XMLHttpRequest();
  x.open("GET", "/api/data");
  x.onload = function () {
    document.getElementById("late").textContent = JSON.parse(x.responseText).msg;
  };
  x.send();
}, 300);
</script>
</body></html>
"""

SECOND = (
    "<!doctype html><html><head><title>probe second</title></head>"
    "<body><h1>Second</h1></body></html>"
)

# 1x1 transparent PNG.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _send(
        self, status: int, ctype: str, body: bytes, extra: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        try:
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError, ConnectionResetError:
            # The browser closed the page while a slow answer (/api/data) was due.
            self.close_connection = True

    def _cookies(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _echo(self) -> bytes:
        return json.dumps(
            {
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "cookies": self._cookies(),
            }
        ).encode()

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, "text/html; charset=utf-8", INDEX.encode())
        elif path == "/second":
            self._send(200, "text/html; charset=utf-8", SECOND.encode())
        elif path == "/echo":
            self._send(200, "application/json", self._echo())
        elif path == "/set-cookie":
            self._send(
                200,
                "application/json",
                self._echo(),
                {"Set-Cookie": "srv_cookie=from-server; Path=/"},
            )
        elif path == "/api/data":
            time.sleep(API_DELAY_S)
            self._send(200, "application/json", json.dumps({"msg": "late text arrived"}).encode())
        elif path == "/blank.png":
            self._send(200, "image/png", PNG)
        else:
            self._send(404, "text/plain", b"not found")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self._send(200, "application/json", self._echo())


def start(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """Start the site on 127.0.0.1 in a daemon thread. Returns (server, base URL)."""
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"
