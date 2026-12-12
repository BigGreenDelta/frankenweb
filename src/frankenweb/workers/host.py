"""The worker side: one engine module served as an MCP server over stdio.

It runs inside the engine group's own venv, under that venv's Python, so it uses
the standard library only (no MCP package: the group venv may not have one). The
core puts the core wheel on sys.path and calls `main(<module>)`; see
frankenweb.workers.client for the argv.

The wire is MCP's stdio transport: one JSON-RPC 2.0 message per line, UTF-8.
Methods: initialize, ping, tools/list, tools/call, notifications/initialized and
notifications/cancelled. Each engine function becomes a tool:

    info()         -> engine_info
    health()       -> engine_health
    fetch(args)    -> engine_fetch
    search(args)   -> engine_search
    parse(args)    -> engine_parse

A tool's result is one text block holding the function's JSON answer.

Rules:
- The host can report privilege failures on stderr. Before importing the engine,
  it moves the protocol to private descriptors and redirects all three standard
  descriptors to /dev/null. Library logs can contain full URLs, even on timeout.
  Engine children inherit the redirection and cannot inherit the protocol.
- No engine code runs privileged. The core starts a worker through
  secrets.engine_drop_argv() (another uid, no capabilities, no_new_privs), and the
  host's first act is secrets.assert_unprivileged(): it exits 126 otherwise. In
  "same-uid" mode (a non-root core whose owner set FW_UNSAFE_SAME_UID_OP=1) the
  host requires only a non-root uid and no_new_privs. The uid change clears the
  parent-death signal, so the host sets it again.
- Call arguments are never logged: they can hold cookies. An engine error becomes
  its type name only, unless the engine raised EngineError, whose message the
  engine wrote for the caller.
"""

import asyncio
import contextlib
import importlib
import inspect
import json
import os
import sys
from collections.abc import Callable
from typing import Any

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
FRAME_TOO_LARGE = -32001  # JSON-RPC server error, distinct from generic failures
MAX_FRAME: int = 64 * 1024 * 1024  # one message, either way
TOOLS = {
    "info": "engine_info",
    "health": "engine_health",
    "fetch": "engine_fetch",
    "search": "engine_search",
    "parse": "engine_parse",
}
NO_ARGS = {"info", "health"}


class EngineError(Exception):
    """An engine's own failure; its message is safe to hand to the caller."""


def take_stdio() -> tuple[int, int]:
    """Move the protocol off fds 0 and 1: return (read fd, write fd), both private."""
    rfd = os.dup(0)  # os.dup makes the copy non-inheritable
    wfd = os.dup(1)
    # Redirect the descriptors themselves to cover native writes and subprocesses.
    with open(os.devnull, "r+b", buffering=0) as null:
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
    return rfd, wfd


class Host:
    def __init__(self, module: Any, write_fd: int) -> None:
        self.module = module
        self.write_fd = write_fd
        self.tools: dict[str, Callable[..., Any]] = {}
        for fn_name, tool in TOOLS.items():
            fn = getattr(module, fn_name, None)
            if callable(fn):
                self.tools[tool] = fn
        self.tasks: dict[Any, asyncio.Task] = {}

    # --- output -----------------------------------------------------------------
    def send(self, msg: dict[str, Any]) -> None:
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        if len(data) > MAX_FRAME:
            msg = {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {"code": FRAME_TOO_LARGE, "message": "answer larger than the frame limit"},
            }
            data = (json.dumps(msg) + "\n").encode()
        view = memoryview(data)
        while view:
            n = os.write(self.write_fd, view)
            view = view[n:]

    def reply(self, rid: Any, result: dict[str, Any]) -> None:
        self.send({"jsonrpc": "2.0", "id": rid, "result": result})

    def error(self, rid: Any, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    # --- dispatch ---------------------------------------------------------------
    def handle(self, line: bytes) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            self.error(None, -32700, "parse error")
            return
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self.error(None, -32600, "invalid request")
            return
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if "id" not in msg:  # a notification: never answered
            if method == "notifications/cancelled" and isinstance(params, dict):
                task = self.tasks.get(params.get("requestId"))
                if task is not None:
                    task.cancel()
            return
        if not isinstance(params, dict):
            self.error(rid, -32602, "params must be an object")
        elif method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            name = getattr(self.module, "NAME", self.module.__name__.rsplit(".", 1)[-1])
            self.reply(
                rid,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": f"fw-worker-{name}", "version": "1"},
                },
            )
        elif method == "ping":
            self.reply(rid, {})
        elif method == "tools/list":
            self.reply(rid, {"tools": [self._describe(t) for t in self.tools]})
        elif method == "tools/call":
            task = asyncio.get_running_loop().create_task(self._call(rid, params))
            self.tasks[rid] = task
            task.add_done_callback(lambda _t, rid=rid: self.tasks.pop(rid, None))
        else:
            self.error(rid, -32601, f"unknown method {str(method)[:80]}")

    def _describe(self, tool: str) -> dict[str, Any]:
        fn = self.tools[tool]
        doc = (inspect.getdoc(fn) or tool).splitlines()[0]
        return {
            "name": tool,
            "description": doc,
            "inputSchema": {"type": "object", "additionalProperties": True},
        }

    async def _call(self, rid: Any, params: dict[str, Any]) -> None:
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = self.tools.get(name) if isinstance(name, str) else None
        if fn is None:
            self.error(rid, -32602, f"unknown tool {str(name)[:80]}")
            return
        if not isinstance(args, dict):
            self.error(rid, -32602, "arguments must be an object")
            return
        try:
            short = next(k for k, v in TOOLS.items() if v == name)
            out = fn() if short in NO_ARGS else fn(args)
            if inspect.isawaitable(out):
                out = await out
            text = json.dumps(out, ensure_ascii=False)
            is_error = False
        except asyncio.CancelledError:
            return  # the caller gave up; MCP says no answer is sent
        except EngineError as exc:
            text, is_error = str(exc)[:500], True
        except Exception as exc:  # noqa: BLE001 - the message may carry a URL or a cookie
            text, is_error = f"engine error: {type(exc).__name__}", True
        self.reply(rid, {"content": [{"type": "text", "text": text}], "isError": is_error})

    async def serve(self, read_fd: int) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=MAX_FRAME)
        with os.fdopen(read_fd, "rb", buffering=0, closefd=False) as pipe:
            await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), pipe)
            while True:
                try:
                    line = await reader.readline()
                except ValueError:  # a frame over the limit: the stream is lost
                    return
                if not line:
                    break
                if line.strip():
                    self.handle(line)
        for task in list(self.tasks.values()):
            task.cancel()


PR_SET_PDEATHSIG = 1
MODES = ("dropped", "same-uid")


def no_new_privs() -> bool:
    for line in open("/proc/self/status").read().splitlines():  # noqa: SIM115, PTH123
        if line.startswith("NoNewPrivs:"):
            return line.split(":", 1)[1].strip() == "1"
    return False


def check_privileges(module_name: str, mode: str) -> None:
    """Before any engine code: exit 126 when this process could regain privileges."""
    if mode == "same-uid":
        if os.geteuid() == 0 or not no_new_privs():
            print(
                f"worker {module_name}: refusing to run engine code: same-uid mode needs"
                " a non-root uid and no_new_privs",
                file=sys.stderr,
            )
            raise SystemExit(126)
        return
    if mode != "dropped":
        print(f"worker {module_name}: unknown privilege mode", file=sys.stderr)
        raise SystemExit(126)
    from frankenweb import secrets

    secrets.assert_unprivileged(f"worker {module_name}")
    try:
        user = secrets.worker_user()
        if (
            os.getresuid() != (user.pw_uid,) * 3
            or os.getresgid() != (user.pw_gid,) * 3
            or os.getgroups()
        ):
            raise OSError(f"expected {user.pw_name} with no supplementary groups")
    except OSError as exc:
        print(f"worker {module_name}: refusing to run engine code: {exc}", file=sys.stderr)
        raise SystemExit(126) from None


def _pdeathsig() -> None:
    import ctypes
    import signal

    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)


def main(module_name: str, mode: str = "dropped") -> None:
    check_privileges(module_name, mode)
    _pdeathsig()
    read_fd, write_fd = take_stdio()
    module = importlib.import_module(module_name)
    host = Host(module, write_fd)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(host.serve(read_fd))


if __name__ == "__main__":  # pragma: no cover - the core starts it through client.BOOT
    main(sys.argv[1], *sys.argv[2:3])
