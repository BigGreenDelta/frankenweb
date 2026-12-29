"""The 1Password CLI is downloaded by the launcher, checked, and only when it is wanted."""

import contextlib
import hashlib
import io
import logging
import os
import threading
import time
import urllib.error
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from frankenweb import optool, store
from frankenweb.launcher import Launcher

CONNECT = "https://connect.example"
BINARY = b"#!/bin/sh\necho stand-in\n"


def _zip(binary: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("op", binary)
        z.writestr("op.sig", b"sig")
    return out.getvalue()


class Server:
    """Stands in for the download host and counts the requests."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.archive = _zip(BINARY)
        self.calls: list[str] = []
        self.failures = 0
        monkeypatch.setattr(optool, "ZIP_SHA256", hashlib.sha256(self.archive).hexdigest())
        monkeypatch.setattr(optool, "BINARY_SHA256", hashlib.sha256(BINARY).hexdigest())
        monkeypatch.setattr(optool.urllib.request, "urlopen", self.open)

    def open(self, url: str, timeout: float) -> io.BytesIO:
        self.calls.append(url)
        if self.failures:
            self.failures -= 1
            raise urllib.error.URLError("no route")
        return io.BytesIO(self.archive)


@pytest.fixture
def server(monkeypatch) -> Server:
    return Server(monkeypatch)


@pytest.fixture
def container(monkeypatch, tmp_path) -> None:
    """Root in the image: Connect on, no op on PATH."""
    monkeypatch.setattr(optool.os, "geteuid", lambda: 0)
    monkeypatch.setattr(optool.platform, "machine", lambda: "x86_64")
    monkeypatch.setenv("FW_OP_CONNECT_HOST", CONNECT)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))


def test_wanted_only_with_connect_in_the_container_and_without_an_op(
    container, monkeypatch, tmp_path
):
    assert optool.wanted(os.environ)
    for host in ("", "http://connect.example"):  # off, or refused
        assert not optool.wanted({**os.environ, "FW_OP_CONNECT_HOST": host})
    assert not optool.wanted({"PATH": os.environ["PATH"]})
    with monkeypatch.context() as m:
        m.setattr(optool.platform, "machine", lambda: "aarch64")
        assert not optool.wanted(os.environ)
    with monkeypatch.context() as m:
        m.setattr(optool.os, "geteuid", lambda: 1000)
        assert not optool.wanted(os.environ)
    op = tmp_path / "bin" / "op"
    op.parent.mkdir()
    op.write_bytes(BINARY)
    op.chmod(0o755)
    assert not optool.wanted(os.environ)


def test_ensure_downloads_once_and_keeps_others_out(server, tmp_path):
    old = os.umask(0o002)  # a loose umask must not make it group writable
    try:
        assert optool.ensure(tmp_path) is True
    finally:
        os.umask(old)
    path = optool.folder(tmp_path) / "op"
    assert path.read_bytes() == BINARY
    for p in (path, path.parent, path.parent.parent):
        assert p.stat().st_mode & 0o777 == 0o755, p
        assert p.stat().st_uid == os.getuid()
    assert [p.name for p in path.parent.iterdir()] == ["op"]
    assert optool.ensure(tmp_path) is False
    assert server.calls == [optool.URL]


def test_a_changed_op_is_replaced(server, tmp_path):
    optool.ensure(tmp_path)
    path = optool.folder(tmp_path) / "op"
    path.write_bytes(b"something else")
    assert not optool.installed(tmp_path)
    assert optool.ensure(tmp_path) is True
    assert path.read_bytes() == BINARY


@pytest.mark.parametrize("pin", ["ZIP_SHA256", "BINARY_SHA256"])
def test_a_wrong_hash_never_lands(server, tmp_path, monkeypatch, pin):
    monkeypatch.setattr(optool, pin, "0" * 64)
    with pytest.raises(ValueError, match="not the pinned one"):
        optool.ensure(tmp_path)
    assert list(optool.folder(tmp_path).iterdir()) == []


def test_an_endless_download_stops(server, tmp_path, monkeypatch):
    monkeypatch.setattr(optool, "MAX_ZIP", 10)
    with pytest.raises(ValueError, match="larger than expected"):
        optool.ensure(tmp_path)


def test_a_trickling_download_stops_in_time(monkeypatch, tmp_path):
    """The limit for the whole download holds while a server sends a little at a time."""
    done = threading.Event()

    class Trickle(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(1 << 20))
            self.end_headers()
            end = time.monotonic() + 10
            with contextlib.suppress(ConnectionError):
                while time.monotonic() < end and not done.wait(0.05):
                    self.wfile.write(b"x")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Trickle) as web:
        threading.Thread(target=web.serve_forever, daemon=True).start()
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setattr(optool, "URL", f"http://127.0.0.1:{web.server_port}/op.zip")
        monkeypatch.setattr(optool, "DOWNLOAD_S", 0.3)
        start = time.monotonic()
        try:
            with pytest.raises(TimeoutError, match="took too long"):
                optool.ensure(tmp_path)
            assert time.monotonic() - start < 5
        finally:
            done.set()
            web.shutdown()


def test_a_linked_folder_is_refused(server, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "op").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OSError, match="symlink"):
        optool.ensure(tmp_path)
    assert server.calls == []


def test_the_launcher_gives_the_core_ops_folder(container, paths):
    launcher = Launcher(paths, "127.0.0.1", 0)
    want = f"{os.environ['PATH']}{os.pathsep}{optool.folder(paths.store)}"
    assert launcher._env()["PATH"] == want
    assert launcher._stage_env(paths)["PATH"] == want


def test_without_connect_the_launcher_never_downloads(container, server, paths, monkeypatch):
    monkeypatch.delenv("FW_OP_CONNECT_HOST")
    launcher = Launcher(paths, "127.0.0.1", 0)
    launcher._start_op(threading.Event())
    assert launcher._env()["PATH"] == os.environ["PATH"]
    assert server.calls == [] and not (paths.store / "op").exists()


def test_the_core_waits_for_op(container, server, paths, caplog):
    caplog.set_level(logging.INFO)
    launcher = Launcher(paths, "127.0.0.1", 0)
    launcher._start_op(threading.Event())
    assert optool.installed(paths.store)  # in place when the core starts


def test_a_failed_download_does_not_hold_the_core_and_is_tried_again(
    container, server, paths, monkeypatch, caplog
):
    from frankenweb import launcher as mod

    monkeypatch.setattr(mod, "OP_RETRY_S", 0.3)
    server.failures = 1
    stop = threading.Event()
    Launcher(paths, "127.0.0.1", 0)._start_op(stop)
    assert not optool.installed(paths.store)
    assert "1Password CLI not ready" in caplog.text and "no route" in caplog.text
    for _ in range(100):
        if optool.installed(paths.store):
            break
        stop.wait(0.05)
    assert optool.installed(paths.store) and len(server.calls) == 2


def test_a_slow_download_does_not_hold_the_core(container, server, paths, monkeypatch):
    from frankenweb import launcher as mod

    release = threading.Event()
    monkeypatch.setattr(mod, "OP_WAIT_S", 0.3)
    monkeypatch.setattr(optool, "ensure", lambda _store: release.wait(10))
    Launcher(paths, "127.0.0.1", 0)._start_op(threading.Event())
    release.set()


def test_gc_keeps_only_the_pinned_op(paths, server):
    optool.ensure(paths.store)
    old = paths.store / "op" / "2.0.0"
    old.mkdir()
    (old / "op").write_bytes(b"old")
    assert "op/2.0.0" in store.gc(paths)
    assert [p.name for p in (paths.store / "op").iterdir()] == [optool.VERSION]


def test_the_image_does_not_carry_op():
    text = (Path(__file__).parent.parent / "deploy" / "Containerfile").read_text()
    steps = "\n".join(ln for ln in text.splitlines() if not ln.startswith("#"))
    assert "agilebits" not in steps and "1password" not in steps.lower()
