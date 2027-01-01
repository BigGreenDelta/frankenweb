"""Browsers in the built image (marker `container`): sync, verify, health, the fw
drop, and that a killed core leaves no browser behind.

Browsers are launched only here, headless, inside the test container.
"""

import json
import time
from pathlib import Path

import pytest
from test_container import IMAGE, MOUNTS, Stack, rt_run

pytestmark = pytest.mark.container

FW_UID = "10001"
ADMIN = "/run/frankenweb-admin/admin.sock"
SETTINGS_UID = "61561"

# Runs in the generation's core venv as root, like the core: launch, then list the
# processes of the browser and its driver with their credentials.
LAUNCH_AND_LIST = r"""
import json, os, sys
from frankenweb import store
from frankenweb.kinds import browsers
from frankenweb.paths import resolve
problem = browsers.prepare_environ(store.resolved(resolve()))
assert problem is None, problem
from playwright.sync_api import sync_playwright
mine = os.getpid()
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    page = b.new_page()
    page.set_content("<p>x</p>")
    procs = []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == mine:
            continue
        try:
            argv = open(f"/proc/{d}/cmdline", "rb").read().split(b"\0")
            lines = open(f"/proc/{d}/status").read().splitlines()
            st = dict(l.split(":", 1) for l in lines if ":" in l)
        except OSError:
            continue
        name = os.path.basename(argv[0].decode(errors="replace"))
        if name == "node" or name.startswith(("chrome", "headless_shell")):
            procs.append({"name": name, "uid": st["Uid"].split(), "capeff": st["CapEff"].strip(),
                          "nnp": st.get("NoNewPrivs", "").strip()})
    b.close()
print(json.dumps(procs))
"""

# The core stand-in for the kill test: launches a browser on its first run only
# (the launcher restarts a dead core), then waits.
CHILD = r"""
import os, sys, time
from frankenweb import store
from frankenweb.kinds import browsers
from frankenweb.paths import resolve
if not os.path.exists("/tmp/launched"):
    open("/tmp/launched", "w").close()
    assert browsers.prepare_environ(store.resolved(resolve())) is None
    from playwright.sync_api import sync_playwright
    p = sync_playwright().start()
    b = p.chromium.launch(headless=True)
    b.new_page().set_content("<p>x</p>")
time.sleep(3600)
"""

SCAN = r"""
import json, os
out = []
for d in os.listdir("/proc"):
    if not d.isdigit() or int(d) == os.getpid():
        continue
    try:
        lines = open(f"/proc/{d}/status").read().splitlines()
        st = dict(l.split(":", 1) for l in lines if ":" in l)
        argv = open(f"/proc/{d}/cmdline", "rb").read().split(b"\0")
    except OSError:
        continue
    out.append({"pid": int(d), "uid": st["Uid"].split()[0], "state": st["State"].split()[0],
                "argv0": argv[0].decode(errors="replace")})
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def stack():
    s = Stack(caps=())
    try:
        # Exercise the separately reachable settings socket as in compose.
        s.up(
            "fw-launcher",
            "--port",
            "9555",
            "--admin-socket",
            ADMIN,
            "--admin-peer-uid",
            SETTINGS_UID,
            label="browsers",
        )
        yield s
    finally:
        s.down()


def _resolved(stack: Stack) -> dict:
    gen = stack.exec("cat", "/var/lib/frankenweb/current").stdout.decode().strip()
    return json.loads(stack.exec("cat", f"/var/lib/frankenweb/gen/{gen}/resolved.json").stdout)


def test_sync_installs_both_browsers_and_verify_covers_them(stack):
    doc = _resolved(stack)
    b = doc["browsers"]
    assert set(b["entries"]) == {"playwright-chromium", "patchright-chromium"}
    listing = stack.exec("ls", "-A", b["path"]).stdout.decode().split()
    assert sorted(listing) == sorted(b["revisions"])
    done = stack.exec("fw", "engines", "verify", check=False)
    assert done.returncode == 0, done.stdout.decode() + done.stderr.decode()
    # Nothing in the browser tree is writable by fw (the browsers' uid).
    writable = stack.exec(
        "find", b["path"], "(", "-perm", "-o+w", "-o", "-user", "fw", ")", "-print"
    ).stdout
    assert writable == b""


@pytest.mark.parametrize("browser", ["playwright-chromium", "patchright-chromium"])
def test_browser_passes_health(stack, browser):
    done = stack.exec("fw", "engines", "health", "--browser", browser, check=False)
    print(done.stdout.decode(), done.stderr.decode())
    out = json.loads(done.stdout)
    assert done.returncode == 0 and out["ok"] is True, out
    assert out["version"]
    # A launch writes nothing into the store: verify still passes.
    assert stack.exec("fw", "engines", "verify", check=False).returncode == 0


def test_browser_reads_late_fetch(stack: Stack) -> None:
    py = _resolved(stack)["groups"]["core"]["venv"] + "/bin/python"
    probe = """
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

from frankenweb import judge, store
from frankenweb.engines.base import BrowserOpts, EngineContext
from frankenweb.engines.patchright import PatchrightBrowser
from frankenweb.engines.playwright import PlaywrightBrowser
from frankenweb.kinds import browsers
from frankenweb.paths import resolve

assert browsers.prepare_environ(store.resolved(resolve())) is None

async def check(engine):
    settled = Event()

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/data":
                settled.wait(timeout=10)
                body = b"Late README text"
            else:
                body = (b"<main>Wait</main><script>fetch('/data').then(r => r.text())"
                        b".then(t => document.querySelector('main').textContent = t)</script>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

    def probe(html):
        # Release the fetch only after the browser took its first snapshot.
        settled.set()
        return judge.may_wait_for_redirect(html)

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/"
            opts = BrowserOpts(redirect_probe=probe, public_payloads=True)
            reply = await engine.run_page(url, opts)
            assert reply.status == "ok", (engine.id, reply.transport_failure)
            assert "<main>Late README text</main>" in reply.html, (engine.id, reply.html)
        finally:
            server.shutdown()
            await engine.stop()

asyncio.run(check(PatchrightBrowser(EngineContext("patchright-stealth", "test"))))
asyncio.run(check(PlaywrightBrowser(EngineContext("playwright-page", "test"))))
"""
    stack.exec(py, "-I", "-B", "-c", probe)


def test_browser_reads_redirected_reload(stack: Stack) -> None:
    py = _resolved(stack)["groups"]["core"]["venv"] + "/bin/python"
    probe = """
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from frankenweb import store
from frankenweb.engines.base import BrowserOpts, EngineContext
from frankenweb.engines.patchright import PatchrightBrowser
from frankenweb.engines.playwright import PlaywrightBrowser
from frankenweb.kinds import browsers
from frankenweb.paths import resolve

assert browsers.prepare_environ(store.resolved(resolve())) is None

async def check(engine):
    requests = []

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/42" and not requests:
                status, body = 401, b"<script>onload = () => location.reload()</script>"
            elif self.path == "/42":
                status, body = 301, b""
            elif self.path == "/42/article":
                status, body = 200, b"<main>Article text</main>"
            else:
                self.send_error(404)
                return
            requests.append((self.path, status))
            self.send_response(status)
            if status == 301:
                self.send_header("Location", "/42/article")
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/42"
            reply = await engine.run_page(url, BrowserOpts(public_payloads=True))
            assert requests == [("/42", 401), ("/42", 301), ("/42/article", 200)], requests
            assert (reply.status, reply.http_status) == ("ok", 200), (engine.id, reply.status)
            assert reply.final_url == url + "/article"
            assert "<main>Article text</main>" in reply.html
        finally:
            server.shutdown()
            await engine.stop()

asyncio.run(check(PatchrightBrowser(EngineContext("patchright-stealth", "test"))))
asyncio.run(check(PlaywrightBrowser(EngineContext("playwright-page", "test"))))
"""
    stack.exec(py, "-I", "-B", "-c", probe)


def test_generation_can_load_ocr_and_keep_standard_typing(stack: Stack) -> None:
    py = _resolved(stack)["groups"]["core"]["venv"] + "/bin/python"
    probe = """
import asyncio, sys
from frankenweb.engines.base import EngineContext
from frankenweb.engines.rapidocr import RapidOcr
from importlib.machinery import PathFinder
engine = RapidOcr(EngineContext("rapidocr", "test"))
asyncio.run(engine.start())
assert asyncio.run(engine.health()).ok
assert PathFinder.find_spec("typing").origin == sys.modules["typing"].__file__
"""
    stack.exec(py, "-I", "-B", "-c", probe)


def test_the_driver_and_browser_run_as_fw_without_capabilities(stack):
    py = _resolved(stack)["groups"]["core"]["venv"] + "/bin/python"
    procs = json.loads(stack.exec(py, "-I", "-B", "-c", LAUNCH_AND_LIST).stdout)
    print(procs)
    names = {p["name"] for p in procs}
    assert "node" in names and any(n.startswith("chrome") for n in names), procs
    for p in procs:
        assert p["uid"] == [FW_UID] * 4, p
        assert p["capeff"] == "0000000000000000", p
        assert p["nnp"] == "1", p


def test_a_killed_core_leaves_no_browser_processes(stack):
    py = _resolved(stack)["groups"]["core"]["venv"] + "/bin/python"
    tag = f"{stack.tag}-kill"
    rt_run(
        "run",
        "-d",
        "--init",
        "--name",
        tag,
        "-v",
        f"{stack.volumes['store']}:{MOUNTS['store']}",
        IMAGE,
        "fw-launcher",
        "--child",
        py,
        "-I",
        "-B",
        "-c",
        CHILD,
    )
    try:

        def scan() -> list[dict]:
            out = rt_run("exec", tag, "/opt/fw/bin/python", "-I", "-c", SCAN).stdout
            return json.loads(out)

        deadline = time.monotonic() + 120
        before: list[dict] = []
        while time.monotonic() < deadline:
            before = scan()
            if any("chrome" in p["argv0"].rsplit("/", 1)[-1] for p in before):
                time.sleep(1)  # let the browser settle its helpers
                before = scan()
                break
            time.sleep(1)
        else:
            raise AssertionError(rt_run("logs", tag, check=False).stderr.decode()[-2000:])
        browser = [p for p in before if p["uid"] == FW_UID]
        assert browser, before
        core = [p for p in before if p["argv0"] == py]
        assert len(core) == 1, before
        pid = str(core[0]["pid"])
        kill9 = "import os, signal, sys; os.kill(int(sys.argv[1]), signal.SIGKILL)"
        rt_run("exec", tag, "/opt/fw/bin/python", "-I", "-c", kill9, pid)
        left: list[dict] = browser
        restarted = False
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            after = scan()
            left = [p for p in after if p["uid"] == FW_UID or p["state"] == "Z"]
            # Reaping can finish during restart backoff. Wait for both events
            # and require a different core pid in the same clean snapshot.
            restarted = any(p["argv0"] == py and str(p["pid"]) != pid for p in after)
            if not left and restarted:
                break
            time.sleep(1)
        assert left == [], left
        assert restarted
    finally:
        rt_run("rm", "-f", tag, check=False)


@pytest.mark.parametrize(("user", "reason"), [("fw", "expected fwworker"), ("fwop", "op user")])
def test_worker_host_refuses_the_wrong_identity_before_import(stack, user, reason):
    done = stack.exec(
        "setpriv",
        f"--reuid={user}",
        f"--regid={user}",
        "--clear-groups",
        "--inh-caps=-all",
        "--bounding-set=-all",
        "--no-new-privs",
        "--",
        "/opt/fw/bin/python",
        "-I",
        "-B",
        "-m",
        "frankenweb.workers.host",
        "never_import",
        check=False,
    )
    assert done.returncode == 126
    assert b"worker never_import: refusing to run engine code" in done.stderr
    assert reason.encode() in done.stderr


def test_dropped_worker_isolation_restart_and_chromium_fetch(stack):
    # A missing listener must not count as a refusal.
    stack.exec(
        "/opt/fw/bin/python",
        "-I",
        "-c",
        "import sys; from pathlib import Path; from frankenweb.control import core_request; "
        "assert core_request(Path(sys.argv[1]), 'GET', '/v0/health') == (200, {'ok': True})",
        ADMIN,
        opts=("--user", f"{SETTINGS_UID}:{SETTINGS_UID}"),
    )
    py = _resolved(stack)["groups"]["core"]["venv"] + "/bin/python"
    probe = Path(__file__).with_name("worker_container.py").read_bytes()
    done = stack.exec(py, "-I", "-B", "-", stdin=probe)
    assert b"FW_UNSAFE_SAME_UID_OP" not in done.stderr
    assert b"worker-page" not in done.stderr
    assert b"dropped worker fetch passed" in done.stdout
    assert stack.exec("fw", "engines", "verify", check=False).returncode == 0
