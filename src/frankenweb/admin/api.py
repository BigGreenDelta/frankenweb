"""The launcher's internal admin API: JSON over HTTP on port 9556.

Read-only calls (GET):
    /v0/health                  {"ok": true}
    /v0/status                  launcher state: generation, pointers, core, live_verify
    /v0/engines                 merged config with lock pins and the core's health
    /v0/generations             generations in the store, current and previous marked
    /v0/stats/fields            every field the usage stats collect
    /v0/stats/summary?days=N    aggregates over N days (1..366)
    /v0/stats/recent?n=N        the last N calls with every field (1..500)

Write calls (POST) that S3.3 and S3.4 will implement. Until then each one is
refused with 501 and does nothing: WRITE_CALLS lists them.

Bound to loopback unless the launcher is told otherwise. Compose binds it inside
the web container for the stack's own network and never publishes it. Every
request must name an allowed Host (exact host:port), so a page in a browser that
somehow reaches the port through a rebinding name is refused too.
"""

import json
import logging
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlsplit

from .. import config as config_mod
from .. import control, lock, store
from ..paths import Paths
from . import statsview

LOG = logging.getLogger("frankenweb.admin")
DEFAULT_PORT = 9556
MAX_BODY = 64 * 1024
# path -> the stage that brings it. Refused (501) until then. A write that changes
# chains.toml or chains.local.toml must restart the core child: the core reads the
# chains at start only.
WRITE_CALLS: dict[str, str] = {
    "/v0/updates/check": "S3.3",
    "/v0/lock/dry-run": "S3.4",
    "/v0/apply": "S3.4",
    "/v0/use": "S3.3",
    "/v0/rollback": "S3.3",
    "/v0/corpus/run": "S5.2",
    "/v0/config": "S3.4",
}


class LauncherView(Protocol):
    """What the admin API reads from the launcher. It never calls a write method."""

    paths: Paths

    def status(self) -> dict[str, Any]: ...


class BadRequest(ValueError):
    pass


def _int_arg(query: dict[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = query.get(name)
    if raw is None:
        return default
    if not raw.isdigit() or not lo <= int(raw) <= hi:
        raise BadRequest(f"{name} must be an integer {lo}..{hi}")
    return int(raw)


def engines_view(paths: Paths) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        cfg, lk = lock.choose(paths)
        locked = lk.data.get("engines", {})
        out["lock"] = lk.path.name
        out["engines"] = [
            {
                "id": s.id,
                "section": s.section,
                "kind": s.kind,
                "group": s.group,
                "enabled": s.enabled,
                "update": s.update,
                "run_mode": s.run_mode,
                "licence": s.table.get("licence"),
                "cost": s.get("cost"),
                "version": s.table.get("version") or s.table.get("tag"),
                "resolved": locked.get(s.id, {}).get("resolved"),
            }
            for s in cfg.specs()
        ]
    except (lock.LockError, config_mod.ConfigError) as exc:
        out["engines"] = []
        out["lock_error"] = str(exc)
    try:
        status, body = control.core_request(paths.core_sock, "GET", "/v0/status", timeout=5)
        out["health"] = body.get("health") if status == 200 else None
        out["core"] = "running" if status == 200 else f"HTTP {status}"
    except control.Unreachable, OSError, ValueError:
        out["health"] = None
        out["core"] = "not running"
    return out


def generations_view(paths: Paths) -> dict[str, Any]:
    cur = store.read_pointer(paths, "current")
    prev = store.read_pointer(paths, "previous")
    gens = []
    for g in store.generations(paths):
        gens.append(
            {
                "id": g.name,
                "current": g.name == cur,
                "previous": g.name == prev,
                "built_at": (g / "resolved.json").stat().st_mtime,
            }
        )
    return {"current": cur, "previous": prev, "generations": gens}


class AdminAPI:
    def __init__(
        self,
        view: LauncherView,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        allow_hosts: tuple[str, ...] = (),
    ) -> None:
        self.view = view
        self.paths = view.paths
        self.extra_hosts = {h.lower() for h in allow_hosts}
        self.server = ThreadingHTTPServer((host, port), _make_handler(self), bind_and_activate=True)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.allowed_hosts = self.extra_hosts | {
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
            f"[::1]:{self.port}",
        }
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self.server.server_address[:2]
        return str(host), int(port)

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self.server.serve_forever, name="admin-api", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # --- routing ------------------------------------------------------------
    def get(self, path: str, query: dict[str, str]) -> tuple[int, Any]:
        routes: dict[str, tuple[set[str], Callable[[], Any]]] = {
            "/v0/health": (set(), lambda: {"ok": True}),
            "/v0/status": (set(), self.view.status),
            "/v0/engines": (set(), lambda: engines_view(self.paths)),
            "/v0/generations": (set(), lambda: generations_view(self.paths)),
            "/v0/stats/fields": (
                set(),
                lambda: {
                    "fields": list(statsview.FIELDS),
                    "columns": statsview.columns(self.paths.stats_db),
                },
            ),
            "/v0/stats/summary": (
                {"days"},
                lambda: statsview.summary(
                    self.paths.stats_db, _int_arg(query, "days", 7, 1, statsview.MAX_DAYS)
                ),
            ),
            "/v0/stats/recent": (
                {"n"},
                lambda: {
                    "fields": list(statsview.FIELDS),
                    "calls": statsview.recent(
                        self.paths.stats_db, _int_arg(query, "n", 50, 1, statsview.MAX_RECENT)
                    ),
                },
            ),
        }
        if path in WRITE_CALLS:
            return HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "use POST"}
        if path not in routes:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "no such call"}
        allowed, fn = routes[path]
        unknown = set(query) - allowed
        if unknown:
            raise BadRequest(f"unknown query keys: {', '.join(sorted(unknown))}")
        return HTTPStatus.OK, fn()

    def post(self, path: str) -> tuple[int, Any]:
        stage = WRITE_CALLS.get(path)
        if stage is None:
            known = path in {"/v0/health", "/v0/status", "/v0/engines", "/v0/generations"}
            if known or path.startswith("/v0/stats/"):
                return HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "use GET"}
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "no such call"}
        return HTTPStatus.NOT_IMPLEMENTED, {
            "ok": False,
            "refused": True,
            "error": f"{path} is not available yet; it arrives with {stage}",
        }


def _make_handler(api: AdminAPI) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "frankenweb-admin"
        sys_version = ""
        timeout = 15  # per socket read: a stalled client cannot hold a thread for good

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib name
            pass  # no access log: page views are not calls, and paths carry no secrets anyway

        def _send(self, status: int, body: Any) -> None:
            data = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _guard(self) -> bool:
            host = (self.headers.get("host") or "").strip().lower()
            if host not in api.allowed_hosts:
                self._send(HTTPStatus.FORBIDDEN, {"ok": False, "error": "host not allowed"})
                return False
            return True

        def _run(self, method: str) -> None:
            try:
                if not self._guard():
                    return
                parts = urlsplit(self.path)
                if method == "GET":
                    pairs = parse_qsl(parts.query, keep_blank_values=True)
                    query = dict(pairs)
                    if len(query) != len(pairs):
                        raise BadRequest("repeated query keys")
                    status, body = api.get(parts.path, query)
                else:
                    if parts.query:
                        raise BadRequest("no query string on a write call")
                    try:
                        size = int(self.headers.get("content-length") or 0)
                    except ValueError:
                        raise BadRequest("bad content-length") from None
                    if not 0 <= size <= MAX_BODY:
                        self._send(
                            HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "too big"}
                        )
                        return
                    self.rfile.read(size)
                    status, body = api.post(parts.path)
                self._send(status, body)
            except BadRequest as exc:
                self._send(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 - never a traceback, never a dead launcher
                LOG.warning("admin API %s %s failed: %s", method, self.path.split("?")[0], exc)
                self._send(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": f"internal error ({type(exc).__name__})"},
                )

        def do_GET(self) -> None:  # noqa: N802 - stdlib name
            self._run("GET")

        def do_POST(self) -> None:  # noqa: N802 - stdlib name
            self._run("POST")

        def _no(self) -> None:
            if self._guard():
                self._send(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "GET or POST"})

        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _no

    return Handler
