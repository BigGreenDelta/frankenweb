"""fw-launcher: PID 1's child in the web container.

It holds the 1Password Connect token in memory, runs the core of the live
generation as a supervised child, hands it the token over a pipe, and answers
on the control socket (token, lock, status, use, restart). A flip restarts the
core child, not the container, so the token survives every flip.
"""

import argparse
import json
import logging
import os
import shutil
import signal
import socket
import stat
import sys
import threading
import time
from pathlib import Path

from . import control, hardening, opreap, optool, store
from .admin.api import SOCKET_NAME as ADMIN_SOCKET
from .admin.api import AdminAPI
from .corpus import proof
from .corpus.runner import Runner
from .mcp.access import FD, Handoff
from .paths import Paths, resolve
from .secrets import (
    CONNECT_HOST_ENV,
    MAX_TOKEN,
    WORKER_USER,
    account,
    clean_connect_token,
    connect_host,
    frame,
    wipe,
)
from .supervisor import DEFAULT_ENV_ALLOW, Managed, least_env

LOG = logging.getLogger("frankenweb.launcher")
CHILD_ENV_PASS = (
    "SITE_SESSIONS",
    "SEARXNG_URL",
    "FETCH_VPN_PROXY",
    "PLAYWRIGHT_BROWSERS_PATH",
    "FW_STATS_RETENTION_DAYS",
    # Docling runs inside the Core, live or staged, and reads its slot count there.
    "DOCLING_WORKERS",
)
# Credentials never ride along with the FW_/UV_/MISE_ pass-through.
SECRET_WORDS = ("PASSWORD", "TOKEN", "SECRET", "KEY", "AUTH", "CREDENTIAL", "BEARER")
PR_SET_CHILD_SUBREAPER = 36
# The first start with 1Password Connect downloads op. The core waits this long for it,
# then starts without it; the download goes on and op works from then on.
OP_WAIT_S = 20.0
OP_RETRY_S = 60.0


def secure_run_dir(run: Path) -> None:
    """Create the run directory 0700 and make sure nobody else owns it or its parent.

    Without XDG_RUNTIME_DIR the parent is /tmp/frankenweb-<uid>, which another user
    could create first and then swap our directory for theirs."""
    uid = os.getuid()
    run.parent.parent.mkdir(parents=True, exist_ok=True)
    for d in (run.parent, run):
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            pass
        st = d.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise OSError(f"{d} is not a plain directory")
        allowed = {uid, 0} if d == run.parent else {uid}
        if st.st_uid not in allowed:
            raise OSError(f"{d} is owned by uid {st.st_uid}, not by us; refusing to use it")
    os.chmod(run, 0o700)


class Launcher:
    def __init__(
        self,
        paths: Paths,
        host: str,
        port: int,
        child_argv: list[str] | None = None,
        subreaper: bool = False,
        admin: Path | None = None,
        admin_peer_uid: int | None = None,
    ):
        self.paths = paths
        # The internal admin API for the settings sidecar: a unix socket path, or
        # None for none. Only admin_peer_uid may connect. Its default is our own uid,
        # which the core shares: the core is refused only when a separate uid is given,
        # as compose does. The default is for development (one uid for launcher and site).
        self.admin = admin
        self.admin_peer_uid = admin_peer_uid
        self.admin_api: AdminAPI | None = None
        self.subreaper = subreaper
        self.fetch_op = optool.wanted(os.environ)
        self.host = host
        self.port = port
        self.child_argv = child_argv
        self.access = Handoff()
        self._token: bytearray | None = None
        self._lock = threading.Lock()
        self._wfd: int | None = None
        self._rfd: int | None = None
        self._corpus_fd: int | None = None
        self.corpus = Runner(paths, self._stage_env, self._handoff)
        self.genid: str | None = None
        # The live generation's verify result at the last core start: a sync leaves a
        # live generation that fails verify in place (it may be a rollback), so this
        # is where it shows (status, log; later the settings site).
        self.live_verify: dict = {"generation": None, "ok": None, "problems": []}
        self.core = Managed(
            "core",
            make_argv=self._argv,
            make_env=self._live_env,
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
        problems = store.verify(self.paths, self.genid)  # never run a tree that changed
        self.live_verify = {"generation": self.genid, "ok": not problems, "problems": problems}
        if problems:
            LOG.error(
                "the live generation %s fails verify, so the core stays down: %s. %s",
                self.genid,
                "; ".join(problems),
                store.fix_hint(self.genid),
            )
            raise OSError(f"generation {self.genid} failed verify: {'; '.join(problems)}"[:500])
        venv = Path(store.resolved(self.paths, self.genid)["groups"]["core"]["venv"])
        return [
            str(venv / "bin" / "python"),
            "-P",  # no current directory on sys.path
            "-m",
            "frankenweb.core",
            # A pre-authentication Core must reject the command line on rollback.
            "--require-mcp-handoff",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--generation",
            self.genid,
        ]

    def _fds(self) -> list[int]:
        rfd, wfd = os.pipe()
        os.set_inheritable(rfd, True)
        with self._lock:  # _push reads _wfd under the same lock
            old, self._rfd, self._wfd = self._wfd, rfd, wfd
            if old is not None:
                os.close(old)
        self._corpus_fd = self.corpus.new_instance()
        return [rfd, self.access.open(), self._corpus_fd]

    def _live_env(self) -> dict[str, str]:
        env = self._env()
        if self._corpus_fd is not None:
            env[proof.FD] = str(self._corpus_fd)
        if self.access.fd is not None:
            env[FD] = str(self.access.fd)
        return env

    def _env(self) -> dict[str, str]:
        return {**self._child_env(self.paths), "FW_TOKEN_FD": str(self._rfd)}

    def _stage_env(self, paths: Paths) -> dict[str, str]:
        # No public server, MCP client credentials or live pipe descriptors.
        allowed = {
            CONNECT_HOST_ENV,
            "FW_OP_USER",
            "FW_UNSAFE_SAME_UID_OP",
            "FW_STATS_RETENTION_DAYS",
            "FW_STORE",
            "FW_CACHE",
            "FW_DATA",
            "FW_RUN",
            "FW_LOCAL",
            "FW_DEFAULTS",
        }
        return {
            k: v
            for k, v in self._child_env(paths).items()
            if not k.startswith("FW_") or k in allowed
        }

    def _child_env(self, paths: Paths) -> dict[str, str]:
        extra = {
            k: v
            for k, v in os.environ.items()
            if k.startswith(("FW_", "UV_", "MISE_")) and not any(w in k for w in SECRET_WORDS)
        }
        extra.update({k: os.environ[k] for k in CHILD_ENV_PASS if k in os.environ})
        extra.pop("FW_TOKEN_FD", None)
        extra.pop(proof.FD, None)
        # No bytecode from the store: the core reads .pyc only from a private prefix
        # that is emptied before every start and never written, so it compiles from
        # the verified sources.
        prefix = paths.run / "pycache"
        shutil.rmtree(prefix, ignore_errors=True)
        extra["PYTHONPYCACHEPREFIX"] = str(prefix)
        extra["PYTHONDONTWRITEBYTECODE"] = "1"
        extra["PYTHONUNBUFFERED"] = "1"
        if self.fetch_op:  # also when it is not there yet: op is looked up at each call
            found = os.environ.get("PATH", os.defpath)
            extra["PATH"] = f"{found}{os.pathsep}{optool.folder(self.paths.store)}"
        for k in ("FW_STORE", "FW_CACHE", "FW_DATA", "FW_RUN", "FW_LOCAL", "FW_DEFAULTS"):
            extra[k] = str(getattr(paths, k[3:].lower()))
        return least_env(DEFAULT_ENV_ALLOW, extra)

    def _handoff(self, channel: socket.socket) -> None:
        with self._lock:
            data = bytearray(frame(bytes(self._token or b"")))
            try:
                channel.sendall(data)
            finally:
                wipe(data)

    def _health(self) -> bool:
        # A failed acknowledgement discarded the channel. The supervisor
        # must give the next child a fresh one even if the private socket works.
        if self.access.sender is None:
            return False
        if self.child_argv:
            return self.core.proc is not None and self.core.proc.poll() is None
        status, body = control.core_request(self.paths.core_sock, "GET", "/health", timeout=5)
        return status == 200 and body.get("ok") is True

    def _push(self) -> None:
        with self._lock:
            if self._wfd is None:
                return
            data = bytearray(frame(bytes(self._token or b"")))
            try:
                os.write(self._wfd, data)
            except OSError as exc:
                LOG.warning("could not hand the token to the core: %s", type(exc).__name__)
            finally:
                wipe(data)

    def status(self) -> dict:
        """Read-only state for the control socket and the admin API."""
        return {
            "launcher_pid": os.getpid(),
            "generation": self.genid,
            "current": store.read_pointer(self.paths, "current"),
            "previous": store.read_pointer(self.paths, "previous"),
            "core": self.core.status(),
            "live_verify": self.live_verify,
            "sessions": "unlocked" if self._token else "locked",
            "connect": self._connect_state(),
        }

    def _connect_state(self) -> str:
        """off (no FW_OP_CONNECT_HOST), missing (no Connect token loaded) or loaded."""
        if connect_host(os.environ) is None:
            return "off"
        with self._lock:
            return "loaded" if self._token else "missing"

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
        if cmd == "load-mcp":
            try:
                ok = self.access.load(conn, req.get("len", 0), rest)
            except ValueError, OSError:
                ok = False
            return {"ok": ok}
        if cmd == "token":
            size = int(req.get("len", 0))
            if not 0 < size <= MAX_TOKEN:
                raise ValueError("token length out of range")
            data = bytearray(rest)
            while len(data) < size:
                chunk = conn.recv(size - len(data))
                if not chunk:
                    break
                data += chunk
            try:
                token = bytearray(clean_connect_token(bytes(data[:size])))
            finally:
                wipe(data)
            with self._lock:
                old, self._token = self._token, token
            wipe(old)
            self.corpus.interrupt()
            self._push()
            return {"ok": True, "sessions": "unlocked"}
        if cmd == "lock":
            with self._lock:
                old, self._token = self._token, None
            wipe(old)
            self.corpus.interrupt()
            self._push()
            return {"ok": True, "sessions": "locked"}
        if cmd == "status":
            return {"ok": True, **self.status()}
        if cmd == "corpus" and set(req) == {"cmd"}:
            return self.corpus.run()
        if cmd in ("use", "restart") and self.corpus.busy.locked():
            return {"ok": False, "error": "corpus running"}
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
        secure_run_dir(self.paths.run)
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

    # --- op ---------------------------------------------------------------------
    def _install_op(self, stop: threading.Event, tried: threading.Event) -> None:
        """Get op into the store, trying again until it works or the launcher stops."""
        while not stop.is_set():
            try:
                fresh = optool.ensure(self.paths.store)
                what = "downloaded and checked" if fresh else "found in the store"
                LOG.info("1Password CLI %s: %s", optool.VERSION, what)
                return
            except Exception as exc:  # noqa: BLE001 - logins wait, everything else works
                LOG.warning(
                    "1Password CLI not ready, so saved logins cannot be read; next try in %d s: %s",
                    OP_RETRY_S,
                    f"{type(exc).__name__}: {exc}"[:300],
                )
            finally:
                tried.set()
            stop.wait(OP_RETRY_S)

    def _start_op(self, stop: threading.Event) -> None:
        if not self.fetch_op:
            return
        tried = threading.Event()
        threading.Thread(
            target=self._install_op, args=(stop, tried), name="op-install", daemon=True
        ).start()
        deadline = time.monotonic() + OP_WAIT_S
        while not tried.wait(0.2) and not stop.is_set() and time.monotonic() < deadline:
            pass

    # --- orphans ------------------------------------------------------------
    def reap_orphans(self) -> list[int]:
        """Kill and reap every child of ours that is not the core.

        The launcher is a child subreaper: whatever the core leaves behind when it
        dies (an op daemon holding the token, a browser) is re-parented here."""
        with self.core._lock, self.corpus.lock:
            proc = self.core.proc
            # S2: engine servers the launcher starts itself must join `known`, or this
            # kills them every 2 s.
            known = {proc.pid} if proc is not None and proc.returncode is None else set()
            if self.corpus.child and self.corpus.child.returncode is None:
                known.add(self.corpus.child.pid)
            killed = []
            for pid in opreap.children(os.getpid()):
                if pid in known:
                    continue
                try:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    killed.append(pid)
                except ProcessLookupError, ChildProcessError:
                    pass
        if killed:
            LOG.warning("killed %d orphaned process(es) left by the core", len(killed))
        return killed

    def _reaper(self, stop: threading.Event) -> None:
        while not stop.wait(2):
            try:
                self.reap_orphans()
            except Exception as exc:  # noqa: BLE001 - keep reaping
                LOG.warning("orphan reaper: %s", type(exc).__name__)

    def run(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        lib = hardening.libc()
        if (
            self.subreaper
            and lib is not None
            and lib.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
        ):
            threading.Thread(target=self._reaper, args=(stop,), name="reaper", daemon=True).start()
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: stop.set())
        srv = self.bind_control()
        if self.admin is not None:  # fails loudly, before the core starts
            self.admin_api = AdminAPI(self, self.admin, self.admin_peer_uid, corpus=self.corpus.run)
            self.admin_api.start()
        threading.Thread(
            target=self.serve_control, args=(srv,), name="control", daemon=True
        ).start()
        waited = False
        while not self.child_argv and not store.read_pointer(self.paths, "current"):
            if not waited:
                LOG.warning("no live generation yet; waiting for fw engines sync")
                waited = True
            if stop.wait(2):
                self._close(srv)
                return
        self._start_op(stop)
        self.core.start()
        stop.wait()
        self.core.stop()
        self.access.close()
        self._close(srv)

    def _close(self, srv: socket.socket) -> None:
        self.corpus.interrupt(close=True)
        if self.admin_api is not None:
            self.admin_api.stop()
        srv.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fw-launcher")
    ap.add_argument("--host", default="0.0.0.0")  # noqa: S104 - the container's published port
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument(
        "--admin-socket",
        type=Path,
        help=f"unix socket of the internal admin API (default: <run dir>/{ADMIN_SOCKET})",
    )
    ap.add_argument(
        "--admin-peer-uid",
        type=int,
        help="the one uid allowed to connect to the admin API (default: our own, which"
        " the core shares; give the settings site's own uid to keep the core out)",
    )
    ap.add_argument(
        "--child",
        nargs=argparse.REMAINDER,
        help="run this command as the token-holding child instead of the core",
    )
    args = ap.parse_args(argv)
    hardening.no_dumps()  # the token lives in this process
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr
    )
    paths = resolve()
    if args.admin_peer_uid is not None:
        worker = account(WORKER_USER)
        if args.admin_peer_uid in {0, os.getuid()} or (
            worker and args.admin_peer_uid == worker.pw_uid
        ):
            ap.error("--admin-peer-uid must be separate from root, the core and the worker")
    Launcher(
        paths,
        args.host,
        args.port,
        args.child or None,
        subreaper=True,
        admin=args.admin_socket or paths.run / ADMIN_SOCKET,
        admin_peer_uid=args.admin_peer_uid,
    ).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
