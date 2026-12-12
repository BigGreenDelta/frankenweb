"""The core side of worker mode: start a worker, supervise it, call its tools.

A worker is the engine group's own venv Python running frankenweb.workers.host,
under the supervisor's rules (own process group, PDEATHSIG, restart with backoff,
down after `max_starts` failed starts, up only after a health call answers ok).
It speaks MCP over stdio (see host.py).

    <drop> <group venv>/bin/python -I -B -X pycache_prefix=<empty dir> -c BOOT \
        <code path> <module> <mode>

- <drop> (drop_argv): as root (the container) secrets.engine_drop_argv(), so the
  worker runs as another uid with no capabilities and no_new_privs, and mode is
  "dropped": the host calls secrets.assert_unprivileged() before any engine code.
  A non-root core cannot change uid: it starts a worker only when the owner set
  FW_UNSAFE_SAME_UID_OP=1 (as for browsers), then with no_new_privs and no
  inheritable capabilities, in mode "same-uid".

- -I: no PYTHON* variables, no user site, no script or current directory on
  sys.path. -B and an empty pycache prefix: no bytecode is written into or read
  from the store, so the verified sources are what runs.
- The code path is the core wheel from the store (its sha256 is checked before
  every start); the group venv does not hold our package.
- The environment is an allowlist (supervisor.engine_env): never a secret, never
  an FW_ or OP_ variable. HOME and the working directory sit in a dedicated
  directory beside the private run dir, emptied before every start, so a library
  that reads or writes ~ sees only its own files. PLAYWRIGHT_AUTO_INSTALL is off:
  browsers come from the store, never from a download at first use.
- No .env file reaches the worker. crawl4ai calls a bare load_dotenv() at import,
  which walks up from the working directory and loads the first .env it finds,
  past the allowlist. PYTHON_DOTENV_DISABLED=1 switches python-dotenv off, and an
  empty, read-only .env in the working directory ends the walk for any dotenv
  version.
- Only fds 0, 1 and 2 are open at launch. The host keeps stderr for privilege
  refusals and redirects it to /dev/null before any engine imports.
"""

import asyncio
import collections
import concurrent.futures
import contextlib
import hashlib
import itertools
import json
import os
import pwd
import select
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import secrets, supervisor
from .host import FRAME_TOO_LARGE, MAX_FRAME, PROTOCOL_VERSIONS

BOOT = (
    "import sys\n"
    "sys.path[:0] = sys.argv[1].split(':')\n"
    "from frankenweb.workers.host import main\n"
    "main(sys.argv[2], sys.argv[3])\n"
)
FORCED_ENV = {"PLAYWRIGHT_AUTO_INSTALL": "false", "PYTHON_DOTENV_DISABLED": "1"}
MAX_QUEUE = MAX_FRAME  # bytes queued for a worker that is not reading
NOTIFY_S = 10.0  # a notification must be in the pipe within this


SAME_UID_DROP = ["setpriv", "--no-new-privs", "--inh-caps=-all", "--"]


def drop_argv() -> tuple[list[str], str]:
    """The prefix that starts a worker unprivileged, and the host's privilege mode."""
    if os.geteuid() == 0:
        return secrets.engine_drop_argv(), "dropped"
    if os.environ.get(secrets.UNSAFE_SAME_UID_OP) == "1":
        return list(SAME_UID_DROP), "same-uid"
    raise OSError(
        "a worker runs only as another uid (a root core drops it, as in the container);"
        f" set {secrets.UNSAFE_SAME_UID_OP}=1 to run it under this uid"
    )


class WorkerError(RuntimeError):
    """The worker answered with an error."""


class WorkerFrameTooLarge(WorkerError):
    """A request or response exceeded the wire limit."""


class WorkerDown(WorkerError):
    """The worker is not up (starting, crashed, down after its restart limit, stopped)."""


class WorkerGone(WorkerDown):
    """The worker exited or broke the protocol while a call was open."""


class WorkerTimeout(WorkerError):
    """No answer in time; the call was cancelled in the worker."""


@dataclass(frozen=True)
class WorkerSpec:
    name: str
    python: Path
    module: str
    code_path: tuple[str, ...]
    state_dir: Path
    env_allow: tuple[str, ...] = ()
    wheel_sha256: str = ""  # checked against code_path[0] before every start; a .whl needs one
    call_timeout_s: float = 30.0
    start_timeout_s: float = 120.0
    health_every_s: float = 60.0
    stable_s: float = 60.0
    max_starts: int = 3
    backoff_s: tuple[float, ...] = (1.0, 3.0, 10.0)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "python": str(self.python),
            "module": self.module,
            "code_path": list(self.code_path),
            "state_dir": str(self.state_dir),
            "env_allow": list(self.env_allow),
            "wheel_sha256": self.wheel_sha256,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> WorkerSpec:
        return cls(
            name=str(d["name"]),
            python=Path(d["python"]),
            module=str(d["module"]),
            code_path=tuple(str(p) for p in d["code_path"]),
            state_dir=Path(d["state_dir"]),
            env_allow=tuple(str(k) for k in d.get("env_allow", ())),
            wheel_sha256=str(d["wheel_sha256"]),
        )


def _settle(fut: concurrent.futures.Future, result: Any = None, exc: BaseException | None = None):
    try:
        if exc is not None:
            fut.set_exception(exc)
        else:
            fut.set_result(result)
    except concurrent.futures.InvalidStateError:
        pass  # the caller gave up first (timeout, cancel)


@dataclass
class _Out:
    data: bytes
    deadline: float  # monotonic: the frame must be in the pipe by then, or the worker is wedged
    fut: concurrent.futures.Future | None = None  # a request's: skipped once its caller gave up


class Rpc:
    """JSON-RPC over the child's pipes. Thread-safe, and nothing in it blocks the caller.

    A reader thread reads answers. A writer thread owns the child's stdin, made
    non-blocking: callers only queue frames (bounded by `max_queue` bytes), so the
    core's event loop never waits on a pipe. A worker that stops reading (a sync hang
    in its engine) is a broken channel: a frame not in the pipe by its call's deadline,
    or a full queue, kills the worker's group and fails every open call. A protocol
    break on the way back does the same. `on_break(reason)` does the kill (the
    supervisor's, so the reason is recorded and the start counted)."""

    def __init__(
        self,
        proc: subprocess.Popen,
        max_frame: int = MAX_FRAME,
        max_queue: int = MAX_QUEUE,
        on_break: Callable[[str], None] | None = None,
    ) -> None:
        if proc.stdin is None or proc.stdout is None:
            raise ValueError("the worker needs pipes on stdin and stdout")
        self.proc = proc
        self.max_frame = max_frame
        self.max_queue = max_queue
        self.on_break = on_break
        self.initialized = False
        self.closed = False
        self.close_reason = ""
        self._broken = False
        self._ids = itertools.count(1)
        self._pending: dict[int, concurrent.futures.Future] = {}
        self._lock = threading.Lock()
        self._cv = threading.Condition()
        self._out: collections.deque[_Out] = collections.deque()
        self._queued = 0
        self._stdin = proc.stdin
        self._wfd = proc.stdin.fileno()
        os.set_blocking(self._wfd, False)
        self._reader = threading.Thread(target=self._read, name="worker-rpc-read", daemon=True)
        self._writer = threading.Thread(target=self._write, name="worker-rpc-write", daemon=True)
        self._reader.start()
        self._writer.start()

    # --- reading --------------------------------------------------------------------
    def _read(self) -> None:
        out = self.proc.stdout
        reason = "worker exited"
        try:
            while out is not None:
                line = out.readline(self.max_frame + 1)
                if not line:
                    break
                if len(line) > self.max_frame or not line.endswith(b"\n"):
                    reason = "worker broke the protocol: frame over the limit"
                    self._break(reason)
                    break
                try:
                    msg = json.loads(line)
                except ValueError, RecursionError:
                    reason = "worker broke the protocol: not JSON"
                    self._break(reason)
                    break
                if not isinstance(msg, dict):
                    continue
                rid = msg.get("id")
                with self._lock:
                    fut = self._pending.pop(rid, None) if type(rid) is int else None
                if fut is not None:
                    _settle(fut, msg)
        except OSError, ValueError:
            pass
        except Exception as exc:  # noqa: BLE001 - any other failure is a protocol break
            reason = f"worker broke the protocol: {type(exc).__name__}"
            self._break(reason)
        finally:
            self._fail_all(reason)

    # --- writing --------------------------------------------------------------------
    def _write(self) -> None:
        poller = select.poll()
        poller.register(self._wfd, select.POLLOUT)
        try:
            while True:
                with self._cv:
                    while not self._out and not self.closed:
                        self._cv.wait()
                    if self.closed:
                        return
                    item = self._out.popleft()
                    self._queued -= len(item.data)
                if item.fut is not None and item.fut.done():
                    continue  # its caller gave up before it was sent
                view = memoryview(item.data)
                while view:
                    left = item.deadline - time.monotonic()
                    if left <= 0:
                        self._break("worker stopped reading its input")
                        return
                    if not poller.poll(min(left, 0.5) * 1000):
                        if self.closed:
                            return
                        continue
                    try:
                        view = view[os.write(self._wfd, view) :]
                    except BlockingIOError:
                        continue
                    except OSError:
                        return  # the worker is gone; the reader reports it
        finally:
            with contextlib.suppress(OSError):
                self._stdin.close()

    def _enqueue(self, data: bytes, timeout_s: float, fut: concurrent.futures.Future | None):
        if len(data) > self.max_frame:
            raise WorkerFrameTooLarge("call larger than the frame limit")
        with self._cv:
            if self.closed:
                raise WorkerGone(self.close_reason or "worker exited")
            full = self._queued + len(data) > self.max_queue
            if not full:
                self._out.append(_Out(data, time.monotonic() + timeout_s, fut))
                self._queued += len(data)
                self._cv.notify()
        if full:  # the caller may be the event loop: the kill runs in a thread
            self._break("worker stopped reading its input: queue full", wait=False)
            raise WorkerGone("worker stopped reading its input: queue full")

    @staticmethod
    def _frame(msg: dict[str, Any]) -> bytes:
        return (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode()

    # --- breaking -------------------------------------------------------------------
    def _break(self, reason: str, wait: bool = True) -> None:
        """Kill the worker and fail every open call: the channel cannot be trusted.

        Only the first break kills. With wait=False the kill runs in a thread of its
        own (it waits for the child), and the open calls fail at once."""
        with self._lock:
            first, self._broken = not self._broken, True
        if first:
            kill = self.on_break or self._kill
            if wait:
                kill(reason)
            else:
                threading.Thread(target=kill, args=(reason,), daemon=True).start()
        self._fail_all(reason)

    def _kill(self, _reason: str) -> None:
        supervisor.kill_group(self.proc, grace_s=0.5)

    def _fail_all(self, reason: str) -> None:
        with self._lock:
            self.closed = True
            self.close_reason = self.close_reason or reason
            pending, self._pending = self._pending, {}
        with self._cv:
            self._out.clear()
            self._queued = 0
            self._cv.notify_all()
        for fut in pending.values():
            _settle(fut, exc=WorkerGone(self.close_reason))

    # --- calls ----------------------------------------------------------------------
    def request(
        self, method: str, params: dict[str, Any], timeout_s: float
    ) -> tuple[int, concurrent.futures.Future]:
        """Queue a request; never blocks. `timeout_s` also bounds its time in the queue."""
        fut: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            if self.closed:
                raise WorkerGone(self.close_reason or "worker exited")
            rid = next(self._ids)
            self._pending[rid] = fut
        try:
            data = self._frame({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            self._enqueue(data, timeout_s, fut)
        except BaseException:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        return rid, fut

    def notify(self, method: str, params: dict[str, Any], timeout_s: float = NOTIFY_S) -> None:
        self._enqueue(
            self._frame({"jsonrpc": "2.0", "method": method, "params": params}), timeout_s, None
        )

    def cancel(self, rid: int, reason: str) -> None:
        with self._lock:
            fut = self._pending.pop(rid, None)
        if fut is not None:
            fut.cancel()
        with contextlib.suppress(WorkerError):
            self.notify("notifications/cancelled", {"requestId": rid, "reason": reason})

    def call_blocking(self, method: str, params: dict[str, Any], timeout_s: float) -> dict:
        rid, fut = self.request(method, params, timeout_s)
        try:
            return fut.result(timeout=timeout_s)
        except concurrent.futures.TimeoutError:
            self.cancel(rid, "timeout")
            raise WorkerTimeout(f"{method}: no answer in {timeout_s:g} s") from None

    def initialize(self, timeout_s: float) -> None:
        msg = self.call_blocking(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSIONS[0],
                "capabilities": {},
                "clientInfo": {"name": "frankenweb", "version": "1"},
            },
            timeout_s,
        )
        result = _result(msg)
        if result.get("protocolVersion") not in PROTOCOL_VERSIONS:
            raise WorkerError("worker speaks an unknown protocol version")
        self.notify("notifications/initialized", {})
        self.initialized = True

    def close(self) -> None:
        """No more calls; the writer closes stdin (it owns the fd) and exits."""
        self._fail_all("worker channel closed")


def _result(msg: dict[str, Any]) -> dict[str, Any]:
    if "error" in msg:
        err = msg["error"] if isinstance(msg["error"], dict) else {}
        if err.get("code") == FRAME_TOO_LARGE:
            raise WorkerFrameTooLarge("answer larger than the frame limit")
        raise WorkerError(f"worker error {err.get('code')}: {str(err.get('message'))[:300]}")
    result = msg.get("result")
    if not isinstance(result, dict):
        raise WorkerError("worker answer has no result")
    return result


def tool_answer(msg: dict[str, Any]) -> Any:
    """The JSON a tool returned, from a tools/call answer."""
    result = _result(msg)
    content = result.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        raise WorkerError("worker answer has no content")
    text = content[0].get("text")
    if not isinstance(text, str):
        raise WorkerError("worker answer is not text")
    if result.get("isError"):
        raise WorkerError(text[:500])
    try:
        return json.loads(text)
    except ValueError, RecursionError:
        raise WorkerError("worker answer is not JSON") from None


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@contextlib.contextmanager
def _directory(name: str, parent: int | None = None) -> Generator[int]:
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _check_parent(fd: int) -> None:
    st = os.fstat(fd)
    if st.st_uid != 0 or st.st_mode & 0o022 or not st.st_mode & 0o001:
        raise OSError("worker parent must be root-owned, searchable and writable only by root")


@contextlib.contextmanager
def _state_parent(path: Path, dropped: bool) -> Generator[int]:
    if not dropped:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _directory(str(path)) as fd:
            yield fd
        return

    # The launcher keeps its sockets under a private 0700 directory. Walk the
    # separate worker path from / without following links or trusting a writable
    # ancestor. Only the final directory may need creating.
    with contextlib.ExitStack() as stack:
        fd = stack.enter_context(_directory("/"))
        _check_parent(fd)
        for part in path.parts[1:-1]:
            fd = stack.enter_context(_directory(part, fd))
            _check_parent(fd)
        try:
            os.mkdir(path.name, 0o711, dir_fd=fd)
        except FileExistsError:
            parent = stack.enter_context(_directory(path.name, fd))
        else:
            parent = stack.enter_context(_directory(path.name, fd))
            os.fchmod(parent, 0o711)  # even under a private umask
        _check_parent(parent)
        yield parent


def _prepare_state(path: Path, dropped: bool) -> None:
    """Build a fresh private tree. Hand it over only after all setup succeeds."""
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise OSError("invalid worker state path")
    user = pwd.getpwnam(secrets.BROWSER_USER) if dropped else None
    with _state_parent(path.parent, dropped) as parent:
        # Linux rmtree uses directory descriptors and refuses a symlink root.
        # A failed or incomplete removal must never lead to reusing old files.
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(path.name, dir_fd=parent)
        os.mkdir(path.name, 0o700, dir_fd=parent)
        with _directory(path.name, parent) as state:
            os.mkdir("home", 0o700, dir_fd=state)
            os.mkdir("cwd", 0o700, dir_fd=state)
            with _directory("home", state) as home, _directory("cwd", state) as cwd:
                flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
                stop = os.open(".env", flags, 0o400, dir_fd=cwd)
                try:
                    os.fchmod(stop, 0o400)
                    if user is not None:
                        for fd in (stop, home, cwd, state):
                            os.fchown(fd, user.pw_uid, user.pw_gid)
                finally:
                    os.close(stop)


class Worker:
    """One supervised worker process and its RPC channel."""

    def __init__(self, spec: WorkerSpec) -> None:
        self.spec = spec
        self.health_detail = ""
        self._privilege_mode: str | None = None
        self._rpc: Rpc | None = None
        self.managed = supervisor.Managed(
            name=f"worker-{spec.name}",
            make_argv=self._argv,
            make_env=self._env,
            health=self._health,
            on_start=self._bind,
            pipes=True,
            cwd=str(spec.state_dir / "cwd"),  # emptied and made again by _argv
            max_starts=spec.max_starts,
            backoff_s=spec.backoff_s,
            health_every_s=spec.health_every_s,
            start_timeout_s=spec.start_timeout_s,
            stable_s=spec.stable_s,
        )

    # --- process ------------------------------------------------------------------
    def _argv(self) -> list[str]:
        s = self.spec
        if s.code_path and s.code_path[0].endswith(".whl") and not s.wheel_sha256:
            raise OSError(f"{s.code_path[0]} has no recorded sha256")
        if s.wheel_sha256 and sha256_of(Path(s.code_path[0])) != s.wheel_sha256:
            raise OSError(f"{s.code_path[0]} does not match its recorded sha256")
        if any(":" in p or not Path(p).is_absolute() for p in s.code_path):
            raise OSError("code path entries must be absolute and hold no ':'")
        if not Path(s.python).is_absolute():
            raise OSError("the worker's python must be an absolute path")
        drop, mode = drop_argv()
        _prepare_state(s.state_dir, mode == "dropped")
        self._privilege_mode = mode
        if mode == "same-uid":
            print(
                f"WARNING: worker {s.name} running with {secrets.UNSAFE_SAME_UID_OP}=1."
                " A worker sharing op's uid may read the token during an op call.",
                file=sys.stderr,
                flush=True,
            )
        no_pyc = s.state_dir / "no-pycache"
        return [
            *drop,
            str(s.python),
            "-I",
            "-B",
            "-X",
            f"pycache_prefix={no_pyc}",
            "-c",
            BOOT,
            ":".join(s.code_path),
            s.module,
            mode,
        ]

    def _env(self) -> dict[str, str]:
        return supervisor.engine_env(
            self.spec.env_allow, {**FORCED_ENV, "HOME": str(self.spec.state_dir / "home")}
        )

    def _bind(self, proc: subprocess.Popen) -> None:
        old, self._rpc = self._rpc, Rpc(proc, on_break=lambda why: self.managed.kill(proc, why))
        if old is not None:
            old.close()

    def _health(self) -> bool:
        rpc = self._rpc
        if rpc is None or rpc.closed:
            return False
        timeout = min(self.spec.call_timeout_s, 30.0)
        try:
            if not rpc.initialized:
                rpc.initialize(timeout)
            answer = tool_answer(rpc.call_blocking("tools/call", _tool("engine_health"), timeout))
        except WorkerGone:
            return False  # it exited: the supervisor records the exit code, not this
        if not isinstance(answer, dict):
            raise WorkerError("engine_health answer is not an object")
        self.health_detail = str(answer.get("detail", ""))[:200]
        return answer.get("ok") is True

    # --- lifecycle ------------------------------------------------------------------
    def start(self) -> None:
        self.managed.start()

    def stop(self) -> None:
        self.managed.stop()
        if self._rpc is not None:
            self._rpc.close()

    @property
    def state(self) -> str:
        return self.managed.state

    def status(self) -> dict[str, Any]:
        status = self.managed.status()
        status["privilege_mode"] = self._privilege_mode if status["pid"] is not None else None
        status["detail"] = self.health_detail
        return status

    def down_reason(self) -> str:
        m = self.managed
        why = f": {m.last_error}" if m.last_error else ""
        return f"worker {self.spec.name} is {m.state}{why}"

    # --- calls ------------------------------------------------------------------------
    def _ready(self) -> Rpc:
        rpc = self._rpc
        if self.managed.state != "up" or rpc is None or rpc.closed or not rpc.initialized:
            raise WorkerDown(self.down_reason())
        return rpc

    async def call(self, tool: str, args: dict[str, Any], timeout_s: float | None = None) -> Any:
        """Call one tool. Fails at once, without waiting, when the worker is not up."""
        rpc = self._ready()
        timeout = timeout_s if timeout_s is not None else self.spec.call_timeout_s
        rid, fut = rpc.request("tools/call", _tool(tool, args), timeout)
        try:
            msg = await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        except TimeoutError:
            rpc.cancel(rid, "timeout")
            raise WorkerTimeout(f"{tool}: no answer in {timeout:g} s") from None
        except asyncio.CancelledError:
            rpc.cancel(rid, "cancelled")  # the caller moved on: stop the work in the worker
            raise
        return tool_answer(msg)


def _tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"name": name, "arguments": args or {}}


def spec_for(
    store: Path,
    run: Path,
    resolved_doc: dict[str, Any],
    engine_id: str,
    module: str,
    env_allow: Sequence[str],
) -> WorkerSpec:
    """A worker spec from a generation's resolved.json: group venv plus the core wheel.

    Worker engines stay disabled by default until workers run under a uid of their
    own: with the core's uid a worker could signal the core and reach the launcher's
    control socket and the core's admin socket (PR 15 review, D3)."""
    if not engine_id or engine_id in (".", "..") or Path(engine_id).name != engine_id:
        raise ValueError("invalid worker id")
    entry = resolved_doc["engines"][engine_id]
    if entry.get("run_mode") != "worker":
        raise ValueError(f"{engine_id} does not run as a worker")
    venv = Path(resolved_doc["groups"][entry["group"]]["venv"])
    wheel = resolved_doc["core_wheel"]
    digest = str(wheel["sha256"])
    wheel_path = store / "cas" / "sha256" / digest[:2] / digest / str(wheel["name"])
    return WorkerSpec(
        name=engine_id,
        python=venv / "bin" / "python",
        module=module,
        code_path=(str(wheel_path),),
        state_dir=run.with_name(run.name + "-workers") / engine_id,
        env_allow=tuple(env_allow),
        wheel_sha256=digest,
    )
