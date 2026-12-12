"""Run inside the browser test image as root. Only this probe enables the worker."""

import asyncio
import dataclasses
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from frankenweb import config, control, store
from frankenweb.kinds import pypi
from frankenweb.paths import resolve
from frankenweb.workers.client import Worker, spec_for

# The host imports this module after setpriv and before answering health.
PROBE = """
import ctypes, os, signal, socket
from pathlib import Path
assert os.getresuid() == (10003,)*3 and os.getresgid() == (10003,)*3
assert not os.getgroups()
assert not any(k.startswith(("OP_", "FW_")) for k in os.environ)
for directory in ("/run/frankenweb", "/home/fwop", "/home/fw"):
    try:
        os.listdir(directory)
    except PermissionError:
        pass
    else:
        raise AssertionError(directory)
for path in ("/run/frankenweb/control.sock", "/run/frankenweb/core.sock",
             "/run/frankenweb-admin/admin.sock"):
    with socket.socket(socket.AF_UNIX) as sock:
        try:
            sock.connect(path)
        except PermissionError:
            pass
        else:
            raise AssertionError(path)
for pid in (CORE_PID, LAUNCHER_PID):
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    else:
        raise AssertionError("worker can signal a privileged process")
sig = ctypes.c_int()
assert ctypes.CDLL(None).prctl(2, ctypes.byref(sig), 0, 0, 0) == 0
assert sig.value == signal.SIGKILL
home = Path.home()
assert home.is_absolute() and home.stat().st_uid == os.geteuid()
(home / "write-check").mkdir()
stop = Path.cwd() / ".env"
assert stop.is_absolute() and stop.read_bytes() == b""
assert stop.stat().st_mode & 0o777 == 0o400
assert stop.stat().st_uid == os.geteuid()
from frankenweb.workers.searxncrawl import health, info, fetch
"""


class Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        # Crawl4AI classifies a near-empty response as an anti-bot challenge.
        self.wfile.write(b"<html><body><article><h1>Worker fetch succeeded</h1>")
        for i in range(1, 21):
            self.wfile.write(
                f"<p>Observation {i}. The browser loaded this page from the local test "
                f"server and extracted the contents of paragraph {i}.</p>".encode()
            )
        self.wfile.write(b"</article></body></html>")

    def log_message(self, format: str, *args: object) -> None:
        pass


async def ready(worker: Worker, previous: int | None = None) -> int:
    async with asyncio.timeout(120):
        while True:
            status = worker.status()
            assert status["state"] != "down", status
            pid = status["pid"]
            if status["state"] == "up" and pid and pid != previous:
                assert status["privilege_mode"] == "dropped"
                assert (await worker.call("engine_info", {}))["version"] == "0.33.2"
                return pid
            await asyncio.sleep(0.1)


async def check() -> None:
    paths = resolve()
    assert paths.run.stat().st_mode & 0o777 == 0o700
    assert paths.run.stat().st_uid == 0
    status = control.call(paths.control_sock, {"cmd": "status"})
    assert status["ok"] and status["core"]["pid"] and status["launcher_pid"]
    assert control.core_request(paths.core_sock, "GET", "/v0/status")[0] == 200
    doc = store.resolved(paths)
    name = "searxncrawl"
    assert name not in doc["engines"]
    group = paths.defaults / "engines" / "groups" / name
    venv, _ = pypi.sync_group(paths.store, name, group, None)
    doc["groups"][name] = {"venv": str(venv)}
    doc["engines"][name] = {"group": name, "run_mode": "worker"}
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = doc["browsers"]["path"]
    allow = config.load(paths, use_local=False).spec(name).get("env_allow", ())
    spec = spec_for(paths.store, paths.run, doc, name, "worker_probe", allow)
    pids = f"CORE_PID = {status['core']['pid']}\nLAUNCHER_PID = {status['launcher_pid']}\n"
    Path("/opt/worker_probe.py").write_text(pids + PROBE)
    worker = Worker(dataclasses.replace(spec, code_path=(*spec.code_path, "/opt"), max_starts=2))
    worker.start()
    try:
        first = await ready(worker)
        os.kill(first, signal.SIGKILL)
        await ready(worker, first)  # repeats the probe and needs a fresh HOME
        assert worker.status()["failed_starts"] == 1
        with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/worker-page"
                reply = await worker.call("engine_fetch", {"url": url}, 60)
            finally:
                server.shutdown()
        assert reply["status"] == "ok" and reply["http_status"] == 200, reply["error"]
        assert "Worker fetch succeeded" in reply["markdown"]
        print("dropped worker fetch passed")
    finally:
        worker.stop()


if __name__ == "__main__":
    asyncio.run(check())
