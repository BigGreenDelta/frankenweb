"""A real launcher, Core and HTTP handshake with synthetic inputs only."""

import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

import pytest
from httpx2 import Client
from test_corpus_runner import POLICY
from test_mcp_settings_discovery import LAN_URL, initialize, tools

from frankenweb import control, corpus, store, supervisor
from frankenweb.corpus import runner
from frankenweb.launcher import Launcher
from frankenweb.mcp import probe
from frankenweb.mcp.access import FD, AccessKey, Handoff, verifier
from frankenweb.paths import Paths


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[list]:
    seen = []

    class Search(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None: ...
        def do_POST(self) -> None:
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            seen.append(
                (self.path, self.headers.get("authorization"), self.headers.get("cookie"), form)
            )
            hits = (
                [dict(title="private result marker", url="https://docs.test/")]
                if len(seen) == 1
                else []
            )
            self.send_response(200 if len(seen) < 3 else 503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(dict(results=hits)).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Search) as server:
        monkeypatch.setenv("SEARXNG_URL", f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield seen
        finally:
            server.shutdown()
            thread.join()


def test_public_lifecycle(
    paths: Paths,
    make_gen: Any,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    provider: list,
) -> None:
    one, two = "a" * 16, "b" * 16
    make_gen(one)
    (paths.defaults / "corpus").mkdir()
    (paths.defaults / "corpus/corpus.toml").write_text(POLICY)
    entry = "frankenweb.engines.searxng:Remote"
    with (paths.defaults / "engines.toml").open("a") as file:
        file.write(f"""
[engines.searxng]
kind="remote"
entry="{entry}"
base_url="env:SEARXNG_URL"
cost="free-remote"
licence="AGPL-3.0-or-later"
update="strict"
""")
    make_gen(
        two,
        dict(
            genid=two,
            groups={},
            engines=dict(
                searxng=dict(
                    run_mode="remote", entry=entry, cost="free-remote", base_url="env:SEARXNG_URL"
                )
            ),
        ),
    )
    store.set_current(paths, one)
    (paths.defaults / "chains.toml").write_text("""schema=1
[steps]
http="http"
browser=[]
stealth=[]
vpn=[]
docs=[]
paid=[]
[chain.default]
steps=["http"]
min_chars=0
[chain.documents]
steps=["docs"]
min_chars=0
""")
    monkeypatch.setenv("FW_RUN", str(paths.run))
    monkeypatch.setenv("FW_SETTINGS_URL", LAN_URL)
    monkeypatch.setenv(FD, "9999")
    assert FD not in supervisor.engine_env([FD])
    # Use the development interpreter against the synthetic generations.
    # Let each public listener bind port zero. A port picked and released by
    # the parent can be taken by another worker before the Core starts.
    script = """from frankenweb import cache,core,paths,store,util
from frankenweb.engines.searxng import Remote
import sys, uvicorn
layout = paths.resolve()
generation = store.read_pointer(layout, "current")
startup = uvicorn.Server.startup
shutdown, close = uvicorn.Server.shutdown, cache.Cache.close
stop_core, stop_remote = core.Core.stop, Remote.stop
async def started(self, *args, **kwargs):
    await startup(self, *args, **kwargs)
    if not self.config.uds:
        port = self.servers[0].sockets[0].getsockname()[1]
        util.atomic_write(layout.run / f"{generation}.port", str(port))
async def drained(self, *args, **kwargs):
    await shutdown(self, *args, **kwargs)
    print(generation, "admin" if self.config.uds else "public", flush=True)
def closed(self):
    close(self)
    print(generation, "cache", flush=True)
async def stopped(self):
    print(self.generation, "stopping", flush=True)
    await stop_core(self)
    print(self.generation, "stopped", flush=True)
async def remote_stopped(self):
    await stop_remote(self)
    print("stopped remote", flush=True)
uvicorn.Server.startup, uvicorn.Server.shutdown = started, drained
cache.Cache.close = closed
core.Core.stop, Remote.stop = stopped, remote_stopped
sys.exit(core.main(["--require-mcp-handoff","--port","0","--generation",generation]))"""
    launcher = Launcher(paths, "127.0.0.1", 0, child_argv=[sys.executable, "-c", script])
    assert FD not in launcher._env()
    stop = threading.Event()
    thread = threading.Thread(target=launcher.run, args=(stop,), daemon=True)
    thread.start()
    token = secrets.token_hex(32).encode()

    def cli(*args: str, stdin: bytes = token) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "frankenweb.cli", *args],
            input=stdin,
            capture_output=True,
            timeout=30,
        )

    def wait(gen: str) -> tuple[int, str]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                status, body = control.core_request(paths.core_sock, "GET", "/health", timeout=1)
                if status == 200 and body.get("generation") == gen:
                    port = int((paths.run / f"{gen}.port").read_text())
                    return port, f"http://127.0.0.1:{port}/mcp"
            except control.Unreachable, OSError:
                pass
            time.sleep(0.1)
        pytest.fail("Core never ready")

    try:
        port, url = wait(one)
        pinned = launcher.corpus.live_endpoint()
        result = runner.checked(pinned, one, corpus.load(paths.defaults).digest, "empty")
        assert result["failed"] == [] and "proof" not in result
        for endpoint in ("/health", "/v0/fetch", "/mcp"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", endpoint, headers={"X-Forwarded-For": "127.0.0.1"})
            assert conn.getresponse().status == 401
            conn.close()
        assert cli("secrets", "load-mcp", stdin=b"bad input").returncode != 0
        assert cli("secrets", "load-mcp").returncode == 0
        assert not launcher._token
        assert cli("secrets", "load-mcp", stdin=b"different").returncode != 0
        with Client(
            base_url=f"http://127.0.0.1:{port}",
            trust_env=False,
            headers={
                "accept": "application/json, text/event-stream",
                "authorization": "Bearer " + token.decode(),
            },
        ) as web:
            assert LAN_URL in tools(web)["crawl"]["description"]
            handshake = initialize(web)
            assert handshake["serverInfo"]["websiteUrl"] == LAN_URL
            assert LAN_URL in handshake["instructions"]
        assert probe.check(url, token, one) == one
        assert cli("mcp-check", "--server", url, "--search").returncode != 0
        assert not provider
        assert cli("mcp-check", "--server", url, stdin=b"wrong").returncode != 0
        assert cli("mcp-check", "--server", url, "--generation", two).returncode != 0
        assert cli("secrets", "load", stdin=b"fake-op").returncode == 0
        assert cli("secrets", "lock").returncode == 0
        first = launcher.core.proc
        assert first and first.poll() is None
        assert control.call(paths.control_sock, {"cmd": "use", "target": two})["ok"]
        assert first.poll() == 0
        port, url = wait(two)
        second = launcher.core.proc
        assert second and second is not first
        with pytest.raises(RuntimeError, match="instance changed"):
            runner.checked(pinned, two, corpus.load(paths.defaults).digest, "empty")
        check = cli("mcp-check", "--server", url, "--generation", two)
        assert check.returncode == 0 and check.stdout == two.encode() + b"\n"
        assert not provider
        search = ("mcp-check", "--server", url, "--search")
        success = cli(*search, "--generation", two)
        assert success.returncode == 0 and success.stdout == two.encode() + b"\n"
        assert not success.stderr
        for _ in range(2):
            failed = cli(*search)
            assert failed.returncode == 1 and not failed.stdout and b"SearXNG" in failed.stderr
            assert b"private result marker" not in failed.stderr and token not in failed.stderr
        assert len(provider) == 3
        for path, auth, cookie, form in provider:
            assert path == "/search" and auth is None and cookie is None
            assert form["q"] == ["Python programming language"]
        assert token not in check.stderr and token not in str(launcher.status()).encode()
        assert FD not in launcher._env()
        assert token not in str(launcher._live_env()).encode()
        assert launcher.core.proc and token not in str(launcher.core.proc.args).encode()
        # The Core remains running while its live launcher channel goes away.
        launcher.access.close()
        deadline = time.monotonic() + 3
        for route in ("/health", "/mcp", "/v0/fetch"):
            while True:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                conn.request("GET", route, headers={"Authorization": "Bearer " + token.decode()})
                status = conn.getresponse().status
                conn.close()
                if status == 401:
                    break
                if time.monotonic() > deadline:
                    pytest.fail("Public port did not relock")
                time.sleep(0.02)
        assert second.poll() is None
    finally:
        stop.set()
        thread.join(20)
    assert not thread.is_alive()
    for child in (first, second):
        assert child.poll() == 0
        with pytest.raises(ProcessLookupError):
            os.killpg(child.pid, 0)
    output = capfd.readouterr()
    logs = str(output).encode()
    assert token not in logs and b"private result marker" not in logs
    assert b"Python programming language" not in logs
    for gen in (one, two):
        events = [
            line.removeprefix(gen + " ")
            for line in output.out.splitlines()
            if line.startswith(gen + " ")
        ]
        # The listener drains can finish in either order, both before Core.stop.
        assert sorted(events[:2]) == ["admin", "public"]
        assert events[2:] == ["stopping", "cache", "stopped"]
    assert logs.count(b"stopped remote") == 1
    for path in paths.data.rglob("*"):
        if path.is_file():
            assert token not in path.read_bytes()


def test_probe_rejects_open_server(monkeypatch: pytest.MonkeyPatch) -> None:
    class Open:
        def __init__(self, *args: Any, **kwargs: Any) -> None: ...
        def request(self, *args: Any) -> None:
            assert "Authorization" not in args[-1]

        def getresponse(self) -> Any:
            return self

        status = 200

        def close(self) -> None: ...

    monkeypatch.setattr(http.client, "HTTPConnection", Open)
    with pytest.raises(ValueError):
        probe.check("http://127.0.0.1/mcp", b"fake")


@pytest.mark.parametrize(
    "mutation", ["generation", "provider", "credits", "error", "cache", "empty", "url"]
)
def test_unusable_search_result(mutation: str) -> None:
    page: dict = dict(
        status="ok",
        from_cache=False,
        engine=dict(id="searxng", generation="current"),
        cost={"class": "free-remote", "credits": 0},
        blocks=[dict(type="links", items=[dict(text="Hit", href="https://example.test")])],
    )

    def verify() -> None:
        probe.verify_hits(dict(content=[dict(type="text", text=json.dumps(page))]), "current")

    verify()
    match mutation:
        case "generation":
            page["engine"]["generation"] = "other"
        case "provider":
            page["engine"]["id"] = "other"
        case "credits":
            page["cost"]["credits"] = 1
        case "error":
            page["status"] = "error"
        case "cache":
            page["from_cache"] = True
        case "empty":
            page["blocks"] = []
        case "url":
            page["blocks"][0]["items"][0]["href"] = "file:///secret"
    with pytest.raises(ValueError):
        verify()


def test_required_handoff_without_descriptor(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from frankenweb import core

    monkeypatch.delenv(FD, raising=False)
    monkeypatch.setattr(core.hardening, "no_dumps", lambda: True)
    monkeypatch.setattr(core.logs, "setup", lambda *_: None)

    async def forbidden(*args: Any) -> None:
        pytest.fail("Started a public listener without a launcher descriptor")

    monkeypatch.setattr(core, "serve", forbidden)
    with pytest.raises(SystemExit) as exc:
        core.main(["--generation", "test", "--require-mcp-handoff"])
    assert exc.value.code == 2 and "Missing live launcher channel" in capsys.readouterr().err


def test_readiness_rejects_flip_after_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    from frankenweb.mcp.catalog import TOOLS

    health = []

    class Server:
        def request(self, method: str, path: str, body: str | None, headers: dict) -> None:
            self.status = 200
            if headers.get("Authorization") != "Bearer synthetic":
                self.status = 401
            elif path == "/health":
                health.append("a" * 16 if not health else "b" * 16)
                self.payload = dict(ok=True, generation=health[-1])
            elif method == "DELETE":
                pass
            else:
                assert body
                rpc = json.loads(body)
                if rpc["method"] == "notifications/initialized":
                    self.status = 202
                    return
                result = (
                    dict(serverInfo={"name": "web"}, protocolVersion=probe.VERSION)
                    if rpc["method"] == "initialize"
                    else dict(
                        tools=[dict(name=k, inputSchema=t.input_schema) for k, t in TOOLS.items()]
                    )
                )
                self.payload = dict(jsonrpc="2.0", id=rpc["id"], result=result)

        def getresponse(self) -> Any:
            return self

        def read(self, _size: int) -> bytes:
            return json.dumps(self.payload).encode()

        def getheader(self, name: str, _default: str) -> str:
            return "application/json" if name == "Content-Type" else "synthetic"

        def close(self) -> None: ...

    monkeypatch.setattr(probe, "connect", lambda *_: Server())
    with pytest.raises(ValueError, match="probe failed"):
        probe.check("http://127.0.0.1/mcp", b"synthetic")
    assert len(health) == 2


def handoff_load(handoff: Handoff, token: bytes) -> bool:
    with socket.socket() as control:
        return handoff.load(control, len(token), token)


def receive(handoff: Handoff, monkeypatch: pytest.MonkeyPatch) -> AccessKey:
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.setenv(FD, str(handoff.open()))
    return AccessKey.receive()


def test_failed_initial_load_allows_corrected_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Handoff()
    first, corrected = secrets.token_hex().encode(), secrets.token_hex().encode()
    socket.close(h.open())  # child died before it read the startup frame
    try:
        assert not handoff_load(h, first)
        assert h.digest is None
        key = receive(h, monkeypatch)
        assert not key.accepts(b"Bearer " + first)
        assert handoff_load(h, corrected)
        assert key.accepts(b"Bearer " + corrected)
        assert not handoff_load(h, first)
        assert key.accepts(b"Bearer " + corrected)
        assert h.digest == verifier(corrected)
    finally:
        h.close()


@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("response", [b"", b"?", b"P?", b"P"])
def test_uncertain_load_discards_channel(
    prior: bool, response: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Handoff()
    token = secrets.token_hex().encode()
    try:
        if prior:
            receive(h, monkeypatch)
            assert handoff_load(h, token)
        # Simulate a child that stops responding or sends a malformed acknowledgement.
        with socket.socket(fileno=h.open()) as child:
            assert h.sender
            h.sender.settimeout(0.1)
            if response:
                child.sendall(response)
            assert not handoff_load(h, token)
            assert h.digest == (verifier(token) if prior else None)
            assert h.sender is None
            assert not handoff_load(h, token)
        replacement = receive(h, monkeypatch)
        assert replacement.accepts(b"Bearer " + token) == prior
        other = secrets.token_hex().encode()
        assert handoff_load(h, other) != prior
        assert replacement.accepts(b"Bearer " + other) != prior
    finally:
        h.close()


@pytest.mark.parametrize("confirm", [b"?", b""], ids=["wrong-byte", "eof"])
def test_unconfirmed_verifier_never_opens_listener(
    monkeypatch: pytest.MonkeyPatch, confirm: bytes
) -> None:
    from frankenweb.secrets import frame

    h = Handoff()
    token = secrets.token_hex().encode()
    try:
        key = receive(h, monkeypatch)
        assert h.sender
        h.sender.sendall(frame(verifier(token)))
        assert h.sender.recv(1) == b"P"
        assert not key.accepts(b"Bearer " + token)
        if confirm:
            h.sender.sendall(confirm)
        else:
            h.sender.shutdown(socket.SHUT_WR)
        # Wait for the receiver to close. Even a transient application would
        # send an acknowledgement before channel teardown clears the key.
        assert h.sender.recv(1) == b""
        assert not key.accepts(b"Bearer " + token)
    finally:
        h.close()


def test_lost_applied_reply_relocks_core(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = Launcher(paths, "127.0.0.1", 0)
    h = launcher.access
    token = secrets.token_hex().encode()
    key = receive(h, monkeypatch)
    sender = h.sender
    original = socket.socket.recv
    lost = False

    def lose_ack(sock: socket.socket, *args: Any) -> bytes:
        nonlocal lost
        data = original(sock, *args)
        if sock is sender and data == b"1":
            lost = True
            raise TimeoutError
        return data

    monkeypatch.setattr(socket.socket, "recv", lose_ack)
    monkeypatch.setattr(control, "core_request", lambda *args, **kw: (200, {"ok": True}))
    try:
        assert launcher._health()
        assert not handoff_load(h, token)
        assert lost and h.digest is None
        assert not launcher._health()
        deadline = time.monotonic() + 2
        while key.accepts(b"Bearer " + token) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not key.accepts(b"Bearer " + token)
        replacement = receive(h, monkeypatch)
        assert launcher._health()
        assert not replacement.accepts(b"Bearer " + token)
        assert handoff_load(h, secrets.token_hex().encode())
    finally:
        h.close()
