"""A real launcher, Core and HTTP handshake with synthetic inputs only."""

import http.client
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from frankenweb import control, store, supervisor
from frankenweb.launcher import Launcher
from frankenweb.mcp import probe
from frankenweb.mcp.access import FD
from frankenweb.paths import Paths


def test_public_lifecycle(
    paths: Paths, make_gen: Any, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    one, two = "a" * 16, "b" * 16
    make_gen(one)
    make_gen(two)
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
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}/mcp"
    monkeypatch.setenv("FW_RUN", str(paths.run))
    monkeypatch.setenv(FD, "9999")
    assert FD not in supervisor.engine_env([FD])
    # Use the development interpreter against the synthetic generations.
    script = """from frankenweb import core,paths,store
import sys
core.main(["--port",sys.argv[1],"--generation",store.read_pointer(paths.resolve(),"current")])"""
    launcher = Launcher(
        paths, "127.0.0.1", port, child_argv=[sys.executable, "-c", script, str(port)]
    )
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

    def wait(gen: str) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                status, body = control.core_request(paths.core_sock, "GET", "/health", timeout=1)
                if status == 200 and body.get("generation") == gen:
                    return
            except control.Unreachable, OSError:
                pass
            time.sleep(0.1)
        pytest.fail("Core never ready")

    try:
        wait(one)
        for endpoint in ("/health", "/v0/fetch", "/mcp"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", endpoint, headers={"X-Forwarded-For": "127.0.0.1"})
            assert conn.getresponse().status == 401
            conn.close()
        assert cli("secrets", "load-mcp", stdin=b"bad input").returncode != 0
        assert cli("secrets", "load-mcp").returncode == 0
        assert not launcher._token
        assert cli("secrets", "load-mcp", stdin=b"different").returncode != 0
        assert probe.check(url, token, one) == one
        assert cli("mcp-check", "--server", url, stdin=b"wrong").returncode != 0
        assert cli("mcp-check", "--server", url, "--generation", two).returncode != 0
        assert cli("secrets", "load", stdin=b"fake-op").returncode == 0
        assert cli("secrets", "lock").returncode == 0
        assert control.call(paths.control_sock, {"cmd": "use", "target": two})["ok"]
        wait(two)
        check = cli("mcp-check", "--server", url, "--generation", two)
        assert check.returncode == 0 and check.stdout == two.encode() + b"\n"
        assert token not in check.stderr and token not in str(launcher.status()).encode()
        assert FD not in launcher._env()
        assert token not in str(launcher._live_env()).encode()
        assert launcher.core.proc and token not in str(launcher.core.proc.args).encode()
    finally:
        stop.set()
        thread.join(20)
    assert not thread.is_alive()
    assert token not in str(capfd.readouterr()).encode()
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
