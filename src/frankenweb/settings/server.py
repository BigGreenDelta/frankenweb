"""fw-settings: the settings and stats site (port 9561).

No login in this iteration (his decision): the site must be reachable from the
LAN only. Layers, all at one choke point before any route runs:

- bind: loopback by default. A wider bind comes only from --host or
  FW_SETTINGS_BIND, which deploy sets; compose publishes the port on
  ${FW_SETTINGS_BIND:-127.0.0.1}.
- Host: every request (GET included) must carry a Host that exactly matches one
  allowed origin, so a rebinding DNS name cannot read the pages.
- Origin: every POST must carry an Origin that is one of the allowed origins
  (not missing, not "null"). A cross-site Sec-Fetch-Site is refused as well, but
  browsers send Sec-Fetch-* only to trustworthy origins (https, localhost), so on
  a plain-http LAN address the Origin check carries the load alone.
- CSRF: every form carries a token, an HMAC of a SameSite=Strict, HttpOnly
  cookie under a key that lives in this process only.

Allowed origins: --allow-origin (repeatable) and FW_SETTINGS_ORIGINS (comma list),
for example http://192.0.2.10:9561. Without any, only the loopback origins of the
bound port are allowed.

Every page reads the launcher's admin API; the site holds no state of its own.
"""

import argparse
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from ..corpus import RUN_TIMEOUT
from ..paths import resolve
from ..readdeadline import REQUEST_DEADLINE_S, deadline_reader
from . import pages

LOG = logging.getLogger("frankenweb.settings")
# Not 9560: a staging web service runs there (FW_PORT=9560) in the same compose project.
DEFAULT_PORT = 9561
ADMIN_SOCKET = "admin.sock"  # admin.api.SOCKET_NAME; a test ties the two
COOKIE = "fw_csrf"
COOKIE_RE = re.compile(r"[0-9a-f]{32}")
ENGINE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
MAX_FORM = 8 * 1024
ADMIN_TIMEOUT_S = 10
HANDLER_TIMEOUT_S = 15.0  # per socket read: a stalled client cannot hold a thread for good
# form action -> admin API write call. Each one is refused by the router until its stage.
ACTIONS = {"check-updates": "/v0/updates/check", "rollback": "/v0/rollback"}
SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    # same-origin, not no-referrer: no-referrer makes browsers send "Origin: null"
    # on form posts, which the Origin check refuses.
    "referrer-policy": "same-origin",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "cache-control": "no-store",
}


class ConfigError(ValueError):
    pass


HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
ORIGIN_RE = re.compile(
    rf"(https?)://(\[[0-9a-f:.]+\]|{HOST_LABEL}(?:\.{HOST_LABEL})*)(?::([0-9]{{1,5}}))?"
)
DEFAULT_PORTS = {"http": 80, "https": 443}


def parse_origin(raw: str) -> str:
    """scheme://host[:port] exactly as a browser sends it in Origin.

    Anything a browser would never send is an error, not something to repair:
    control characters, whitespace, user info, a path (even "/"), a query, a
    non-ASCII host (browsers send punycode), a port with a sign or leading zeros,
    out of range, or the scheme's default (browsers leave :80 and :443 out).
    Only letter case is folded, as browsers do.
    """
    bad = ConfigError(f"not an origin (scheme://host[:port], as a browser sends it): {raw!r}")
    if not raw.isascii() or any(c.isspace() or not c.isprintable() for c in raw):
        raise bad
    value = raw.lower()
    m = ORIGIN_RE.fullmatch(value)
    if not m:
        raise bad
    scheme, host, port = m.groups()
    try:
        if host.startswith("["):
            ipaddress.IPv6Address(host[1:-1])
        elif host.replace(".", "").isdigit():
            ipaddress.IPv4Address(host)
    except ValueError:
        raise bad from None
    if port is not None:
        if port != str(int(port)) or not 1 <= int(port) <= 65535:
            raise bad
        if int(port) == DEFAULT_PORTS[scheme]:
            raise ConfigError(f"browsers leave :{port} out of {scheme} origins: {raw!r}")
    return value


def socket_path(raw: str | Path) -> Path:
    text = str(raw)
    path = Path(text)
    if not path.is_absolute() or "\0" in text or len(text.encode()) >= 108:
        raise ConfigError(f"--admin-socket must be an absolute unix socket path: {text!r}")
    return path


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: Path, timeout: float) -> None:
        super().__init__("admin", timeout=timeout)
        self._path = str(path)

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self._path)
        except OSError:
            s.close()
            raise
        self.sock = s


class AdminClient:
    """The launcher's admin API over its unix socket: no TCP, no proxy, no redirects."""

    def __init__(self, path: str | Path, timeout: float = ADMIN_TIMEOUT_S) -> None:
        self.path = socket_path(path)
        self.timeout = timeout

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        # A corpus run waits for sync and up to two paced requests per case.
        timeout = RUN_TIMEOUT if (method, path) == ("POST", "/v0/corpus/run") else self.timeout
        conn = _UnixConnection(self.path, timeout)
        try:
            data = json.dumps(body or {}).encode() if method == "POST" else None
            headers = {"content-type": "application/json"} if data is not None else {}
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()
        try:
            parsed = json.loads(raw or b"{}")
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            # Every answer of the admin API is a JSON object. Anything else is an
            # error, even with a 200: the pages read it with .get().
            status = HTTPStatus.BAD_GATEWAY if resp.status == 200 else resp.status
            return status, {"ok": False, "error": f"HTTP {resp.status}: not a JSON object"}
        return resp.status, parsed

    def get(self, path: str) -> tuple[dict | None, str | None]:
        """(body, None) on 200, else (None, a short error for the page)."""
        try:
            code, body = self.call("GET", path)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return None, f"{type(exc).__name__}: {exc}"[:200]
        if code != 200:
            return None, f"HTTP {code}: {body.get('error', '')}"[:200]
        return body, None


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class SettingsSite:
    def __init__(
        self,
        admin: AdminClient,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        origins: tuple[str, ...] = (),
        handler_timeout: float = HANDLER_TIMEOUT_S,
        request_deadline: float = REQUEST_DEADLINE_S,
    ) -> None:
        self.admin = admin
        self.handler_timeout = handler_timeout
        self.request_deadline = request_deadline
        self.key = secrets.token_bytes(32)  # process memory only; a restart resets tokens
        given = [parse_origin(o) for o in origins]  # before the bind: a bad value binds nothing
        self.server = ThreadingHTTPServer((host, port), _make_handler(self))
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        allowed = given or [
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        ]
        self.origins = frozenset(allowed)
        self.hosts = frozenset(urlsplit(o).netloc for o in allowed)
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self.server.server_address[:2]
        return str(host), int(port)

    def start(self) -> None:
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # --- CSRF ---------------------------------------------------------------
    def token_for(self, cookie: str) -> str:
        return hmac.new(self.key, b"csrf:" + cookie.encode(), hashlib.sha256).hexdigest()

    def check_token(self, cookie: str | None, token: str | None) -> bool:
        if not cookie or not token or not COOKIE_RE.fullmatch(cookie):
            return False
        return hmac.compare_digest(self.token_for(cookie), token)

    # --- pages --------------------------------------------------------------
    def page(self, path: str, query: dict[str, str], csrf: str) -> tuple[str, pages.Markup]:
        routes: dict[str, tuple[set[str], Callable[[], tuple[str, pages.Markup]]]] = {
            "/": (set(), self._overview),
            "/engines": (set(), lambda: self._engines(csrf)),
            "/usage": ({"days"}, lambda: self._usage(_int(query, "days", 7, 1, 366))),
            "/calls": ({"n"}, lambda: self._calls(_int(query, "n", 50, 1, 500))),
        }
        if path not in routes:
            raise Refused(HTTPStatus.NOT_FOUND, "no such page")
        allowed, fn = routes[path]
        if set(query) - allowed:
            raise Refused(HTTPStatus.BAD_REQUEST, "unknown query keys")
        return fn()

    def _overview(self) -> tuple[str, pages.Markup]:
        status, e1 = self.admin.get("/v0/status")
        gens, e2 = self.admin.get("/v0/generations")
        summ, e3 = self.admin.get("/v0/stats/summary?days=7")
        errors = [e for e in (e1, e2, e3) if e]
        totals = (summ or {}).get("totals") if summ else None
        return "Overview", pages.overview(status, gens, totals, errors[:1])

    def _engines(self, csrf: str) -> tuple[str, pages.Markup]:
        body, e1 = self.admin.get("/v0/engines")
        status, e2 = self.admin.get("/v0/status")
        errors = [e for e in (e1, e2) if e]
        return "Engines", pages.engines(body, status, csrf, errors[:1])

    def _usage(self, days: int) -> tuple[str, pages.Markup]:
        body, err = self.admin.get(f"/v0/stats/summary?days={days}")
        return "Usage", pages.usage(body, days, [err] if err else [])

    def _calls(self, n: int) -> tuple[str, pages.Markup]:
        body, err = self.admin.get(f"/v0/stats/recent?n={n}")
        return "Calls", pages.calls(body, n, [err] if err else [])

    def action(self, name: str, form: dict[str, str]) -> pages.Markup:
        target = ACTIONS.get(name)
        if target is None:
            raise Refused(HTTPStatus.NOT_FOUND, "no such action")
        extra = set(form) - {"csrf", "engine"}
        if extra:
            raise Refused(HTTPStatus.BAD_REQUEST, "unknown form fields")
        payload: dict[str, Any] = {}
        if "engine" in form:
            if not ENGINE_RE.fullmatch(form["engine"]):
                raise Refused(HTTPStatus.BAD_REQUEST, "bad engine id")
            payload["engine"] = form["engine"]
        try:
            code, answer = self.admin.call("POST", target, payload)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return pages.result(name, 0, None, f"{type(exc).__name__}: {exc}"[:200])
        return pages.result(name, code, answer, None)


def _int(query: dict[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = query.get(name)
    if raw is None:
        return default
    if not raw.isdigit() or not lo <= int(raw) <= hi:
        raise Refused(HTTPStatus.BAD_REQUEST, f"{name} must be {lo}..{hi}")
    return int(raw)


def _cookie(header: str | None) -> str | None:
    for part in (header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == COOKIE:
            return value
    return None


def _make_handler(site: SettingsSite) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "frankenweb-settings"
        sys_version = ""
        timeout = site.handler_timeout

        def setup(self) -> None:
            super().setup()
            # One deadline for the whole request, not only per read: a client that
            # dribbles a header line before each timeout is still cut off.
            self.rfile.close()
            self.rfile = deadline_reader(self.connection, site.request_deadline, self.timeout)

        def end_headers(self) -> None:
            # Every reply carries the security headers, the stdlib's own error
            # replies (431, a bad request line) included.
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            super().end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib name
            pass

        def _send(
            self,
            status: int,
            body: bytes,
            ctype: str = "text/html; charset=utf-8",
            cookie: str | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(body)))
            if cookie:
                self.send_header(
                    "set-cookie", f"{COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Strict"
                )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _guard(self, unsafe: bool) -> None:
            """The one choke point: Host for every request, Origin for every write."""
            host = (self.headers.get("host") or "").strip().lower()
            if host not in site.hosts:
                raise Refused(HTTPStatus.FORBIDDEN, "host not allowed")
            if not unsafe:
                return
            if (self.headers.get("sec-fetch-site") or "").lower() == "cross-site":
                raise Refused(HTTPStatus.FORBIDDEN, "cross-site request")
            origin = (self.headers.get("origin") or "").strip().lower()
            if origin not in site.origins:
                raise Refused(HTTPStatus.FORBIDDEN, "origin not allowed")

        def _serve(self, method: str) -> None:
            try:
                self._guard(unsafe=method not in ("GET", "HEAD"))
                if method not in ("GET", "HEAD", "POST"):
                    raise Refused(HTTPStatus.METHOD_NOT_ALLOWED, "GET or POST only")
                parts = urlsplit(self.path)
                if method == "POST":
                    self._post(parts.path, parts.query)
                else:
                    self._get(parts.path, parts.query)
            except Refused as exc:
                self._send(exc.status, pages.error_page(exc.status, str(exc)))
            except Exception as exc:  # noqa: BLE001 - never a traceback to the browser
                LOG.warning("settings %s failed: %s", method, type(exc).__name__)
                self._send(500, pages.error_page(500, "internal error"))

        def _get(self, path: str, raw_query: str) -> None:
            if path == "/style.css":
                if raw_query:
                    raise Refused(HTTPStatus.BAD_REQUEST, "no query here")
                self._send(200, pages.CSS.encode(), "text/css; charset=utf-8")
                return
            pairs = parse_qsl(raw_query, keep_blank_values=True)
            query = dict(pairs)
            if len(query) != len(pairs):
                raise Refused(HTTPStatus.BAD_REQUEST, "repeated query keys")
            cookie = _cookie(self.headers.get("cookie"))
            fresh = None
            if not cookie or not COOKIE_RE.fullmatch(cookie):
                cookie = fresh = secrets.token_hex(16)
            title, body = site.page(path, query, site.token_for(cookie))
            self._send(200, pages.layout(title, path, body), cookie=fresh)

        def _post(self, path: str, raw_query: str) -> None:
            if raw_query:
                raise Refused(HTTPStatus.BAD_REQUEST, "no query on a form post")
            ctype = (self.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ctype != "application/x-www-form-urlencoded":
                raise Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "form posts only")
            length = self.headers.get("content-length")
            if length is None:
                raise Refused(HTTPStatus.LENGTH_REQUIRED, "content-length required")
            if not (length.isascii() and length.isdigit()):  # no sign, spaces or "_"
                raise Refused(HTTPStatus.BAD_REQUEST, "bad content-length")
            size = int(length)
            if size > MAX_FORM:
                raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "form too big")
            try:
                raw = self.rfile.read(size).decode("utf-8", errors="strict")
                pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=bool(raw))
            except TimeoutError:
                raise Refused(HTTPStatus.BAD_REQUEST, "body shorter than content-length") from None
            except ValueError:
                raise Refused(HTTPStatus.BAD_REQUEST, "malformed form") from None
            form = dict(pairs)
            if len(form) != len(pairs):
                raise Refused(HTTPStatus.BAD_REQUEST, "repeated form fields")
            if not site.check_token(_cookie(self.headers.get("cookie")), form.get("csrf")):
                raise Refused(HTTPStatus.FORBIDDEN, "missing or bad CSRF token")
            if not path.startswith("/actions/"):
                raise Refused(HTTPStatus.NOT_FOUND, "no such action")
            name = path.removeprefix("/actions/")
            body = site.action(name, form)
            self._send(200, pages.layout("Result", path, body))

        def do_GET(self) -> None:  # noqa: N802 - stdlib name
            self._serve("GET")

        def do_HEAD(self) -> None:  # noqa: N802 - stdlib name
            self._serve("HEAD")

        def do_POST(self) -> None:  # noqa: N802 - stdlib name
            self._serve("POST")

        def _other(self) -> None:
            self._serve(self.command)

        do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _other

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fw-settings", description="frankenweb settings site")
    ap.add_argument(
        "--host",
        default=os.environ.get("FW_SETTINGS_BIND") or "127.0.0.1",
        help="bind address (default: FW_SETTINGS_BIND, else loopback)",
    )
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument(
        "--admin-socket",
        help="the launcher's admin API socket (default: <run dir>/admin.sock)",
    )
    ap.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        metavar="URL",
        help=f"an allowed origin, e.g. http://192.0.2.10:{DEFAULT_PORT} (repeatable)",
    )
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr
    )
    # The comma list may carry spaces around its items; inside an item they are errors.
    env_origins = [o.strip() for o in os.environ.get("FW_SETTINGS_ORIGINS", "").split(",")]
    try:
        site = SettingsSite(
            # resolve() only without the flag: it needs a home directory, and compose
            # runs this site as a uid with no passwd entry.
            AdminClient(args.admin_socket or str(resolve().run / ADMIN_SOCKET)),
            args.host,
            args.port,
            tuple(args.allow_origin + [o for o in env_origins if o]),
        )
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:  # a bad FW_SETTINGS_BIND or a taken port
        print(f"error: cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 2
    LOG.info("settings site on %s:%s for %s", *site.address, ", ".join(sorted(site.origins)))
    try:
        site.server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
