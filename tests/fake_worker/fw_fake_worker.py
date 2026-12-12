"""A fake worker-side engine for tests/test_workers.py. No network.

The core starts it exactly like a real worker (frankenweb.workers.host), with this
directory on the code path. FAKE_MODE (passed through the worker's allowlist)
picks a behaviour at import; the URL picks one per fetch.
"""

import asyncio
import os
import subprocess
import sys
import time
from typing import Any

from frankenweb.workers.host import EngineError

NAME = "fake"
MODE = os.environ.get("FAKE_MODE", "")
STATE = {"cancelled": 0, "started": time.time()}

if MODE == "crash_on_start":
    raise SystemExit(5)
if MODE == "print":
    print("library noise on stdout at import", flush=True)
    os.write(2, b"library noise on stderr at import\n")
if MODE == "linger":  # a worker that takes a moment to stop: its children get that time
    import signal

    signal.signal(signal.SIGTERM, lambda *_: (time.sleep(0.5), os._exit(0)))
DOTENV_FOUND = ""
if MODE == "dotenv":  # what crawl4ai does at import (crawl4ai/config.py)
    import dotenv

    DOTENV_FOUND = dotenv.find_dotenv()
    dotenv.load_dotenv()

TERM_CHILD = """
import os, signal, sys
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
# Group and direct signals can both arrive before exit. Record receipt once.
signal.signal(signal.SIGTERM, lambda *_: (os.pwrite(fd, b"term", 0), os._exit(0)))
print("ready", flush=True)
while True:
    signal.pause()
"""

TERM_ORPHAN = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], stdout=subprocess.PIPE)
assert child.stdout.readline() == b"ready\\n"
print(child.pid)
"""


def _protocol_fd() -> int:
    """The host's private write fd: the only pipe above 2 open for writing."""
    import fcntl

    for fd in sorted(int(f) for f in os.listdir("/proc/self/fd")):
        if fd <= 2:
            continue
        try:
            if os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:") and (
                fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY
            ):
                return fd
        except OSError:
            continue
    raise RuntimeError("no protocol fd")


def info() -> dict[str, Any]:
    """Everything a test needs to see about the process."""
    fds = {}
    for fd in os.listdir("/proc/self/fd"):
        try:
            fds[fd] = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            fds[fd] = "?"
    return {
        "pid": os.getpid(),
        "pgid": os.getpgid(0),
        "env": dict(os.environ),
        "fds": fds,
        "cwd": os.getcwd(),
        "sys_path": sys.path,
        "isolated": sys.flags.isolated,
        "dont_write_bytecode": sys.flags.dont_write_bytecode,
        "pycache_prefix": sys.pycache_prefix,
        "cancelled": STATE["cancelled"],
        "dotenv_found": DOTENV_FOUND,
        "status": {
            k: v.strip()
            for k, v in (ln.split(":", 1) for ln in open("/proc/self/status") if ":" in ln)  # noqa: SIM115
            if k in ("NoNewPrivs", "CapInh", "CapEff")
        },
        "pdeathsig": _pdeathsig(),
    }


def _pdeathsig() -> int:
    import ctypes

    sig = ctypes.c_int(0)
    ctypes.CDLL(None).prctl(2, ctypes.byref(sig), 0, 0, 0)  # PR_GET_PDEATHSIG
    return sig.value


def health() -> dict[str, Any]:
    """ok unless FAKE_MODE says otherwise."""
    if MODE == "print":
        print("noise during health")
    return {"ok": MODE != "unhealthy", "detail": f"fake mode {MODE or 'normal'}"}


async def fetch(args: dict[str, Any]) -> dict[str, Any]:
    """Behaviour by URL."""
    url = args["url"]
    if MODE == "print":
        os.write(1, b"noise during fetch\n")
        print(url, file=sys.stderr, flush=True)
    if url == "https://example.test/escaped":
        from frankenweb.workers import host

        # Each text fits, but quoting the tool result in JSON-RPC exceeds the frame.
        host.MAX_FRAME = 4096
        return {"status": "ok", "html": "\\" * 600, "markdown": "\\" * 600}
    if url == "fake://crash":
        os._exit(9)
    if url == "fake://slow":
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            STATE["cancelled"] += 1
            raise
    if url == "fake://hang":  # a sync hang: the host stops reading its input
        time.sleep(3600)
    if url == "fake://raw-deep":  # one deeply nested frame straight onto the wire
        os.write(_protocol_fd(), ("[" * 200000 + "]" * 200000 + "\n").encode())
        return {"status": "ok", "http_status": 200, "final_url": url}
    if url == "fake://setsid":  # a detached child, like Playwright's Chromium
        # Require the final SIGKILL, even after its parent has exited.
        code = (
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(60)"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True
        )
        assert child.stdout is not None and child.stdout.readline() == b"ready\n"
        return {"status": "ok", "http_status": 200, "final_url": url, "html": str(child.pid)}
    if url == "fake://term-child":  # a child that leaves a marker on SIGTERM
        child = subprocess.Popen(
            [sys.executable, "-c", TERM_CHILD, args["marker"]],
            stdout=subprocess.PIPE,
            start_new_session=bool(args.get("detached")),
        )
        assert child.stdout is not None and child.stdout.readline() == b"ready\n"
        return {"status": "ok", "http_status": 200, "final_url": url, "html": str(child.pid)}
    if url == "fake://term-orphan":  # same group, but its parent is gone: only killpg reaches it
        mid = subprocess.run(
            [sys.executable, "-c", TERM_ORPHAN, TERM_CHILD, args["marker"]],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # the orphan keeps stderr: no wait for its EOF
            check=True,
        )
        return {"status": "ok", "http_status": 200, "final_url": url, "html": mid.stdout.decode()}
    if url == "fake://child-fds":  # what an engine's own child inherits
        out = subprocess.run(
            [sys.executable, "-c", "import os; print(sorted(os.listdir('/proc/self/fd')))"],
            capture_output=True,
            close_fds=False,
            check=True,
        )
        return {"status": "ok", "http_status": 200, "final_url": url, "html": out.stdout.decode()}
    if url == "fake://grandchild":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        return {"status": "ok", "http_status": 200, "final_url": url, "html": str(child.pid)}
    if url == "fake://raise":
        raise ValueError(f"leaky message with {args.get('cookies')}")
    if url == "fake://engine-error":
        raise EngineError("the engine says no")
    if url == "fake://bad-status":
        return {"status": "great", "http_status": 200, "final_url": url}
    return {
        "status": "ok",
        "http_status": 200,
        "final_url": url + "#final",
        "content_type": "text/html",
        "html": "<p>hello</p>",
        "markdown": "hello",
        "error": "",
        "seen": {k: v for k, v in args.items() if k != "cookies"},
        "cookies": len(args.get("cookies") or []),
    }


async def search(args: dict[str, Any]) -> dict[str, Any]:
    """Two hits, or as many as the limit allows."""
    hits = [
        {"url": f"https://example.org/{i}", "title": f"t{i}", "snippet": "s", "rank": i}
        for i in range(1, 3)
    ]
    return {"hits": hits, "query": args.get("query")}
