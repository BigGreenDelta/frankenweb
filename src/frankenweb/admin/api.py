"""The launcher's internal admin API: JSON over HTTP on a unix socket.

Read-only calls (GET):
    /v0/health                  {"ok": true}
    /v0/status                  launcher state: generation, pointers, core, live_verify
    /v0/engines                 merged config with lock pins and the core's health
    /v0/generations             generations in the store, current and previous marked
    /v0/stats/fields            every field the usage stats collect
    /v0/stats/summary?days=N    aggregates over N days (1..366)
    /v0/stats/recent?n=N        the last N calls with every field (1..500)

POST /v0/corpus/run compares the locked candidate with current. Other writes
in WRITE_CALLS are refused with 501 until S3.3 and S3.4.

Who can reach it:
- There is no TCP listener. The router's fetchers (and later its browsers) run in
  the same network namespace as the launcher and fetch any URL a caller names, so
  anything on a TCP port there is one redirect away from them. A unix socket is
  not a URL.
- In compose the socket lives in its own directory, a volume shared by the web
  and settings services only, never the run volume with control.sock.
- Every connection's peer uid (SO_PEERCRED) must be the one allowed uid. Compose
  passes --admin-peer-uid, the settings sidecar's own uid; the launcher, the core
  and every engine run as another uid, so even a process inside the web container
  that finds the socket is refused before a byte is read.
- Without --admin-peer-uid (a plain `uv run`, or the image's default command) the
  allowed uid is the launcher's own, the core's too, and the socket sits in the run
  directory beside control.sock. That mode is for development, where the launcher
  and the site share one uid: it keeps the fetchers out (a unix socket is not a
  URL), but not other code running as that uid, which could use control.sock anyway.
- Requests that carry Origin or any Sec-Fetch-* header come from a browser and
  are refused: nothing legitimate here is a browser.
"""

import json
import logging
import os
import socket
import socketserver
import stat
import struct
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlsplit

from .. import config as config_mod
from .. import control, lock, store
from ..paths import Paths
from ..readdeadline import REQUEST_DEADLINE_S, deadline_reader
from . import statsview

LOG = logging.getLogger("frankenweb.admin")
SOCKET_NAME = "admin.sock"
MAX_BODY = 64 * 1024
HANDLER_TIMEOUT_S = 15.0  # per socket read: a stalled client cannot hold a thread for good
# path -> the stage that brings it. Refused (501) until then. A write that changes
# chains.toml or chains.local.toml must restart the core child: the core reads the
# chains at start only.
WRITE_CALLS: dict[str, str] = {
    "/v0/updates/check": "S3.3",
    "/v0/lock/dry-run": "S3.4",
    "/v0/apply": "S3.4",
    "/v0/use": "S3.3",
    "/v0/rollback": "S3.3",
    "/v0/config": "S3.4",
}


class LauncherView(Protocol):
    """What the admin API reads from the launcher. It never calls a write method."""

    paths: Paths

    def status(self) -> dict[str, Any]: ...


class BadRequest(ValueError):
    pass


def peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def content_length(raw: str | None) -> int:
    """Plain ASCII digits only: no sign, spaces, underscores or other numerals."""
    if raw is None or raw == "":
        return 0
    if not (raw.isascii() and raw.isdigit()):
        raise BadRequest("bad content-length")
    return int(raw)


def secure_socket_dir(d: Path) -> None:
    """The socket's directory: a plain directory, owned by us or root, that no one
    else can write (or a planted socket could stand in for ours).

    A directory we create gets 0755 whatever the umask: under umask 002 a plain
    mkdir would give 0775, which the check below refuses. Others may traverse it to
    reach the socket, which is 0600 and owned by the allowed uid."""
    try:
        d.mkdir(parents=True)
    except FileExistsError:
        pass
    else:
        d.chmod(0o755)
    st = d.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"{d} is not a plain directory")
    if st.st_uid not in {os.getuid(), 0}:
        raise OSError(f"{d} is owned by uid {st.st_uid}; refusing to put the admin socket there")
    if st.st_mode & 0o022:
        raise OSError(f"{d} is writable by others; refusing to put the admin socket there")


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allowed_uid: int = -1
    refused: int = 0

    def verify_request(self, request: Any, client_address: Any) -> bool:
        try:
            uid = peer_uid(request)
        except OSError:
            return False
        if uid != self.allowed_uid:
            self.refused += 1
            if self.refused <= 3 or self.refused % 100 == 0:
                LOG.warning("admin API: refused a connection from uid %d", uid)
            return False
        return True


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
        path: Path,
        allowed_uid: int | None = None,
        handler_timeout: float = HANDLER_TIMEOUT_S,
        request_deadline: float = REQUEST_DEADLINE_S,
        corpus: Callable[[], dict] | None = None,
    ) -> None:
        self.corpus = corpus
        self.view = view
        self.handler_timeout = handler_timeout
        self.request_deadline = request_deadline
        self.paths = view.paths
        self.path = path
        self.allowed_uid = os.getuid() if allowed_uid is None else allowed_uid
        secure_socket_dir(path.parent)
        path.unlink(missing_ok=True)
        old = os.umask(0o177)
        try:
            self.server = _Server(str(path), _make_handler(self))
        finally:
            os.umask(old)
        self.server.allowed_uid = self.allowed_uid
        if self.allowed_uid != os.getuid():
            os.chown(path, self.allowed_uid, -1)  # 0600: only that uid (and root) may connect
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self.server.serve_forever, name="admin-api", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.path.unlink(missing_ok=True)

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
        if path in WRITE_CALLS or path == "/v0/corpus/run":
            return HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "use POST"}
        if path not in routes:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "no such call"}
        allowed, fn = routes[path]
        unknown = set(query) - allowed
        if unknown:
            raise BadRequest(f"unknown query keys: {', '.join(sorted(unknown))}")
        return HTTPStatus.OK, fn()

    def post(self, path: str) -> tuple[int, Any]:
        if path == "/v0/corpus/run":
            if not self.corpus:
                return HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False}
            report = self.corpus()
            code = {"busy": 409, "daily-limit": 429}.get(report.get("error", ""), 200)
            return code, report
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
        timeout = api.handler_timeout

        def setup(self) -> None:
            super().setup()
            # One deadline for the whole request, not only per read: a client that
            # dribbles a byte before each timeout is still cut off.
            self.rfile.close()
            self.rfile = deadline_reader(self.connection, api.request_deadline, self.timeout)

        def address_string(self) -> str:
            return "admin.sock"  # a unix peer has no address

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib name
            pass  # no access log: page views are not calls, and paths carry no secrets anyway

        def _send(self, status: int, body: Any) -> None:
            data = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _guard(self) -> bool:
            browser = "origin" in self.headers or any(
                k.lower().startswith("sec-fetch-") for k in self.headers
            )
            if browser:
                self._send(HTTPStatus.FORBIDDEN, {"ok": False, "error": "browser requests refused"})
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
                    if (
                        "transfer-encoding" in self.headers
                        or len(self.headers.get_all("content-length", [])) > 1
                    ):
                        raise BadRequest("ambiguous body length")
                    size = content_length(self.headers.get("content-length"))
                    if not 0 <= size <= MAX_BODY:
                        self._send(
                            HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "too big"}
                        )
                        return
                    try:
                        data = self.rfile.read(size)
                        if len(data) != size:
                            raise BadRequest("body shorter than content-length")
                    except TimeoutError:
                        raise BadRequest("body shorter than content-length") from None
                    if parts.path == "/v0/corpus/run" and data.strip() not in (b"", b"{}"):
                        raise BadRequest("corpus takes no arguments")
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
