"""The core side of worker mode: start a worker, supervise it, call its tools.

A worker is the engine group's own venv Python running frankenweb.workers.host,
under the supervisor's rules (own process group, PDEATHSIG, restart with backoff,
down after `max_starts` failed starts, up only after a health call answers ok).
It speaks MCP over stdio (see host.py).

    <group venv>/bin/python -I -B -X pycache_prefix=<empty dir> -c BOOT <code path> <module>

- -I: no PYTHON* variables, no user site, no script or current directory on
  sys.path. -B and an empty pycache prefix: no bytecode is written into or read
  from the store, so the verified sources are what runs.
- The code path is the core wheel from the store (its sha256 is checked before
  every start); the group venv does not hold our package.
- The environment is an allowlist (supervisor.engine_env): never a secret, never
  an FW_ or OP_ variable. HOME is a private directory under the data dir and the
  working directory is the worker's own, so a library that reads or writes ~ or
  ./.env sees only its own files. PLAYWRIGHT_AUTO_INSTALL is off: browsers come
  from the store, never from a download at first use.
- Only fds 0, 1 and 2 are open in the child. stderr is inherited (an undrained
  pipe would block the worker); call arguments never reach it.
"""

import asyncio
import concurrent.futures
import hashlib
import itertools
import json
import shutil
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import supervisor
from .host import MAX_FRAME, PROTOCOL_VERSIONS

BOOT = (
    "import sys\n"
    "sys.path[:0] = sys.argv[1].split(':')\n"
    "from frankenweb.workers.host import main\n"
    "main(sys.argv[2])\n"
)
FORCED_ENV = {"PLAYWRIGHT_AUTO_INSTALL": "false"}


class WorkerError(RuntimeError):
    """The worker answered with an error."""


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
    wheel_sha256: str = ""  # checked against code_path[0] before every start when set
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
            wheel_sha256=str(d.get("wheel_sha256", "")),
        )


def _settle(fut: concurrent.futures.Future, result: Any = None, exc: BaseException | None = None):
    try:
        if exc is not None:
            fut.set_exception(exc)
        else:
            fut.set_result(result)
    except concurrent.futures.InvalidStateError:
        pass  # the caller gave up first (timeout, cancel)


class Rpc:
    """JSON-RPC over the child's pipes. Thread-safe; one reader thread per process."""

    def __init__(self, proc: subprocess.Popen, max_frame: int = MAX_FRAME) -> None:
        self.proc = proc
        self.max_frame = max_frame
        self.initialized = False
        self.closed = False
        self.close_reason = ""
        self._ids = itertools.count(1)
        self._pending: dict[int, concurrent.futures.Future] = {}
        self._lock = threading.Lock()
        self._wlock = threading.Lock()
        self._reader = threading.Thread(target=self._read, name="worker-rpc", daemon=True)
        self._reader.start()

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
                    self._kill()
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    reason = "worker broke the protocol: not JSON"
                    self._kill()
                    break
                if not isinstance(msg, dict):
                    continue
                rid = msg.get("id")
                with self._lock:
                    fut = self._pending.pop(rid, None) if isinstance(rid, int) else None
                if fut is not None:
                    _settle(fut, msg)
        except OSError, ValueError:
            pass
        finally:
            self._fail_all(reason)

    def _kill(self) -> None:
        supervisor.kill_group(self.proc, grace_s=0.5)

    def _fail_all(self, reason: str) -> None:
        with self._lock:
            self.closed = True
            self.close_reason = reason
            pending, self._pending = self._pending, {}
        for fut in pending.values():
            _settle(fut, exc=WorkerGone(reason))

    def _send(self, msg: dict[str, Any]) -> None:
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        if len(data) > self.max_frame:
            raise WorkerError("call larger than the frame limit")
        stdin = self.proc.stdin
        if stdin is None:
            raise WorkerGone("worker has no stdin")
        with self._wlock:
            try:
                stdin.write(data)
                stdin.flush()
            except (OSError, ValueError) as exc:
                raise WorkerGone(f"worker stdin closed: {type(exc).__name__}") from None

    def request(self, method: str, params: dict[str, Any]) -> tuple[int, concurrent.futures.Future]:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            if self.closed:
                raise WorkerGone(self.close_reason or "worker exited")
            rid = next(self._ids)
            self._pending[rid] = fut
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except Exception:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        return rid, fut

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def cancel(self, rid: int, reason: str) -> None:
        with self._lock:
            fut = self._pending.pop(rid, None)
        if fut is not None:
            fut.cancel()
        try:
            self.notify("notifications/cancelled", {"requestId": rid, "reason": reason})
        except WorkerError:
            pass

    def call_blocking(self, method: str, params: dict[str, Any], timeout_s: float) -> dict:
        rid, fut = self.request(method, params)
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
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass


def _result(msg: dict[str, Any]) -> dict[str, Any]:
    if "error" in msg:
        err = msg["error"] if isinstance(msg["error"], dict) else {}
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
    except ValueError:
        raise WorkerError("worker answer is not JSON") from None


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Worker:
    """One supervised worker process and its RPC channel."""

    def __init__(self, spec: WorkerSpec) -> None:
        self.spec = spec
        self.health_detail = ""
        self._rpc: Rpc | None = None
        self.managed = supervisor.Managed(
            name=f"worker-{spec.name}",
            make_argv=self._argv,
            make_env=self._env,
            health=self._health,
            on_start=self._bind,
            pipes=True,
            cwd=str(spec.state_dir / "cwd"),
            max_starts=spec.max_starts,
            backoff_s=spec.backoff_s,
            health_every_s=spec.health_every_s,
            start_timeout_s=spec.start_timeout_s,
            stable_s=spec.stable_s,
        )

    # --- process ------------------------------------------------------------------
    def _argv(self) -> list[str]:
        s = self.spec
        if s.wheel_sha256 and sha256_of(Path(s.code_path[0])) != s.wheel_sha256:
            raise OSError(f"{s.code_path[0]} does not match its recorded sha256")
        for sub in ("home", "cwd"):
            (s.state_dir / sub).mkdir(parents=True, exist_ok=True)
        for d in (s.state_dir, s.state_dir / "home", s.state_dir / "cwd"):
            d.chmod(0o700)
        no_pyc = s.state_dir / "no-pycache"
        shutil.rmtree(no_pyc, ignore_errors=True)
        if any(":" in p or not Path(p).is_absolute() for p in s.code_path):
            raise OSError("code path entries must be absolute and hold no ':'")
        if not Path(s.python).is_absolute():
            raise OSError("the worker's python must be an absolute path")
        return [
            str(s.python),
            "-I",
            "-B",
            "-X",
            f"pycache_prefix={no_pyc}",
            "-c",
            BOOT,
            ":".join(s.code_path),
            s.module,
        ]

    def _env(self) -> dict[str, str]:
        return supervisor.engine_env(
            self.spec.env_allow, {**FORCED_ENV, "HOME": str(self.spec.state_dir / "home")}
        )

    def _bind(self, proc: subprocess.Popen) -> None:
        old, self._rpc = self._rpc, Rpc(proc)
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
        return {**self.managed.status(), "detail": self.health_detail}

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
        rid, fut = rpc.request("tools/call", _tool(tool, args))
        try:
            msg = await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        except TimeoutError:
            rpc.cancel(rid, "timeout")
            raise WorkerTimeout(f"{tool}: no answer in {timeout:g} s") from None
        return tool_answer(msg)


def _tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"name": name, "arguments": args or {}}


def spec_for(
    store: Path,
    data: Path,
    resolved_doc: dict[str, Any],
    engine_id: str,
    module: str,
    env_allow: Sequence[str],
) -> WorkerSpec:
    """A worker spec from a generation's resolved.json: group venv plus the core wheel."""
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
        state_dir=data / "workers" / engine_id,
        env_allow=tuple(env_allow),
        wheel_sha256=digest,
    )
