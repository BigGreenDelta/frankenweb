"""fw-launcher: PID 1's child in the web container.

It holds the Service Account token in memory, runs the core of the live
generation as a supervised child, hands it the token over a pipe, and answers
on the control socket (token, lock, status, use, restart). A flip restarts the
core child, not the container, so the token survives every flip.
"""

import argparse
import json
import logging
import os
import signal
import socket
import sys
import threading
from pathlib import Path

from . import control, store
from .paths import Paths, resolve
from .secrets import clean_token, frame
from .supervisor import DEFAULT_ENV_ALLOW, Managed, least_env

LOG = logging.getLogger("frankenweb.launcher")
CHILD_ENV_PASS = (
    "SITE_SESSIONS",
    "SEARXNG_URL",
    "FETCH_VPN_PROXY",
    "PLAYWRIGHT_BROWSERS_PATH",
    "FW_STATS_RETENTION_DAYS",
)


class Launcher:
    def __init__(self, paths: Paths, host: str, port: int, child_argv: list[str] | None = None):
        self.paths = paths
        self.host = host
        self.port = port
        self.child_argv = child_argv
        self._token: bytes | None = None
        self._lock = threading.Lock()
        self._wfd: int | None = None
        self._rfd: int | None = None
        self.genid: str | None = None
        self.core = Managed(
            "core",
            make_argv=self._argv,
            make_env=self._env,
            make_fds=self._fds,
            on_start=lambda _p: self._push(),
            health=self._health,
            health_every_s=30.0,
        )

    # --- core child ---------------------------------------------------------
    def _argv(self) -> list[str]:
        self.genid = store.read_pointer(self.paths, "current")
        if self.child_argv:
            return self.child_argv
        if not self.genid:
            raise OSError("no live generation")
        venv = Path(store.resolved(self.paths, self.genid)["groups"]["core"]["venv"])
        return [
            str(venv / "bin" / "python"),
            "-m",
            "frankenweb.core",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--generation",
            self.genid,
        ]

    def _fds(self) -> list[int]:
        if self._wfd is not None:
            os.close(self._wfd)
        self._rfd, self._wfd = os.pipe()
        os.set_inheritable(self._rfd, True)
        return [self._rfd]

    def _env(self) -> dict[str, str]:
        extra = {k: v for k, v in os.environ.items() if k.startswith(("FW_", "UV_", "MISE_"))}
        extra.update({k: os.environ[k] for k in CHILD_ENV_PASS if k in os.environ})
        extra["FW_TOKEN_FD"] = str(self._rfd)
        extra["PYTHONDONTWRITEBYTECODE"] = "1"
        extra["PYTHONUNBUFFERED"] = "1"
        for k in ("FW_STORE", "FW_CACHE", "FW_DATA", "FW_RUN", "FW_LOCAL", "FW_DEFAULTS"):
            extra[k] = str(getattr(self.paths, k[3:].lower()))
        return least_env(DEFAULT_ENV_ALLOW, extra)

    def _health(self) -> bool:
        if self.child_argv:
            return self.core.proc is not None and self.core.proc.poll() is None
        status, body = control.core_request(self.paths.core_sock, "GET", "/health", timeout=5)
        return status == 200 and body.get("ok") is True

    def _push(self) -> None:
        with self._lock:
            token = self._token
            wfd = self._wfd
        if wfd is None:
            return
        try:
            os.write(wfd, frame(token or b""))
        except OSError as exc:
            LOG.warning("could not hand the token to the core: %s", type(exc).__name__)

    # --- control socket -----------------------------------------------------
    def handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(30)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            line, rest = buf.split(b"\n", 1)
            try:
                req = json.loads(line)
                reply = self._dispatch(req, conn, rest)
            except Exception as exc:  # noqa: BLE001 - report, never crash the launcher
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
            conn.sendall(json.dumps(reply).encode() + b"\n")

    def _dispatch(self, req: dict, conn: socket.socket, rest: bytes) -> dict:
        cmd = req.get("cmd")
        if cmd == "token":
            size = int(req.get("len", 0))
            data = bytearray(rest)
            while len(data) < size:
                chunk = conn.recv(size - len(data))
                if not chunk:
                    break
                data += chunk
            token = clean_token(bytes(data[:size]))
            with self._lock:
                self._token = token
            self._push()
            return {"ok": True, "sessions": "unlocked"}
        if cmd == "lock":
            with self._lock:
                self._token = None
            self._push()
            return {"ok": True, "sessions": "locked"}
        if cmd == "status":
            return {
                "ok": True,
                "launcher_pid": os.getpid(),
                "generation": self.genid,
                "current": store.read_pointer(self.paths, "current"),
                "previous": store.read_pointer(self.paths, "previous"),
                "core": self.core.status(),
                "sessions": "unlocked" if self._token else "locked",
            }
        if cmd == "use":
            genid = store.use(self.paths, str(req.get("target", "")))
            self.core.restart()
            return {"ok": True, "generation": genid}
        if cmd == "restart":
            self.core.restart()
            return {"ok": True}
        return {"ok": False, "error": f"unknown command {cmd!r}"}

    def bind_control(self) -> socket.socket:
        """Bind control.sock (0600 in a 0700 directory). Fails loudly, before the core starts."""
        self.paths.run.mkdir(parents=True, exist_ok=True)
        os.chmod(self.paths.run, 0o700)
        sock_path = self.paths.control_sock
        sock_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            srv.bind(str(sock_path))
        finally:
            os.umask(old)
        srv.listen(8)
        return srv

    def serve_control(self, srv: socket.socket) -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def run(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: stop.set())
        srv = self.bind_control()
        threading.Thread(
            target=self.serve_control, args=(srv,), name="control", daemon=True
        ).start()
        waited = False
        while not self.child_argv and not store.read_pointer(self.paths, "current"):
            if not waited:
                LOG.warning("no live generation yet; waiting for fw engines sync")
                waited = True
            if stop.wait(2):
                srv.close()
                return
        self.core.start()
        stop.wait()
        self.core.stop()
        srv.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fw-launcher")
    ap.add_argument("--host", default="0.0.0.0")  # noqa: S104 - the container's published port
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument(
        "--child",
        nargs=argparse.REMAINDER,
        help="run this command as the token-holding child instead of the core",
    )
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr
    )
    Launcher(resolve(), args.host, args.port, args.child or None).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
