import os
import socket

import pytest

from frankenweb import cli, control, launcher, store
from frankenweb.util import ToolError


def _env(monkeypatch, paths):
    for k in ("defaults", "local", "store", "cache", "data", "run"):
        monkeypatch.setenv(f"FW_{k.upper()}", str(getattr(paths, k)))


def test_sync_reports_the_live_generation_as_live(paths, make_gen, monkeypatch, capsys):
    """F19"""
    _env(monkeypatch, paths)
    make_gen("g1")
    store.set_current(paths, "g1")
    monkeypatch.setattr(store, "sync", lambda p, activate: store.SyncResult("g1", False, False))
    assert cli.main(["engines", "sync", "--locked"]) == 0
    assert "g1: already in the store, live" in capsys.readouterr().out


def test_sync_reports_a_live_generation_that_fails_verify(paths, make_gen, monkeypatch, capsys):
    """D1: the live generation stays live; sync names its problems and the explicit flip."""
    _env(monkeypatch, paths)
    make_gen("g1")
    store.set_current(paths, "g1")
    monkeypatch.setattr(
        store,
        "sync",
        lambda p, activate: store.SyncResult("g2", True, False, ["interpreter changed since sync"]),
    )
    assert cli.main(["engines", "sync", "--locked"]) == 0
    err = capsys.readouterr().err
    assert "g1 fails verify" in err and "interpreter changed" in err
    assert "fw engines sync --locked --activate" in err


def test_tool_errors_are_messages_not_tracebacks(paths, monkeypatch, capsys):
    """F18"""
    _env(monkeypatch, paths)

    def boom(p, activate):
        raise ToolError("uv pip sync core failed (exit 2)")

    monkeypatch.setattr(store, "sync", boom)
    assert cli.main(["engines", "sync", "--locked"]) == 1
    assert capsys.readouterr().err.startswith("error: uv pip sync core failed")


@pytest.mark.skipif(os.getuid() == 0, reason="root is always an accepted peer")
def test_token_is_not_sent_to_a_foreign_socket(monkeypatch):
    """F20: SO_PEERCRED must be us or root."""
    a, b = socket.socketpair()
    with a, b:
        control.check_peer(a)
        monkeypatch.setattr(os, "getuid", lambda: os.geteuid() + 4242)
        with pytest.raises(control.Unreachable, match="not by us"):
            control.check_peer(a)


@pytest.mark.skipif(os.getuid() == 0, reason="root owns everything it creates")
def test_run_dir_owned_by_someone_else_is_refused(tmp_path, monkeypatch):
    """F20: a pre-created /tmp/frankenweb-<uid> of another user is not used."""
    run = tmp_path / "frankenweb-1000" / "frankenweb"
    launcher.secure_run_dir(run)
    assert (run.stat().st_mode & 0o777) == 0o700
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 4242)
    with pytest.raises(OSError, match="owned by uid"):
        launcher.secure_run_dir(run)


def test_run_dir_symlink_is_refused(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    parent = tmp_path / "p"
    parent.mkdir(mode=0o700)
    (parent / "frankenweb").symlink_to(target)
    with pytest.raises(OSError, match="not a plain directory"):
        launcher.secure_run_dir(parent / "frankenweb")


@pytest.mark.skipif(os.getuid() == 0, reason="root is always an accepted peer")
def test_call_refuses_a_socket_served_by_another_uid(paths, monkeypatch):
    """N7: control.call itself checks the peer before it sends anything."""
    import threading

    paths.run.mkdir(parents=True, exist_ok=True)
    sock_path = paths.run / "t.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)
    got: list[bytes] = []

    def serve() -> None:
        conn, _ = srv.accept()
        conn.settimeout(2)
        try:
            got.append(conn.recv(100))
        except TimeoutError:
            pass
        conn.close()

    t = threading.Thread(target=serve)
    t.start()
    real = os.getuid()
    monkeypatch.setattr(control.os, "getuid", lambda: real + 1)
    with pytest.raises(control.Unreachable, match="not by us"):
        control.call(sock_path, {"cmd": "load"}, payload=b"canary-token")
    t.join(5)
    srv.close()
    assert got in ([], [b""])  # nothing was sent


def test_engines_status_shows_a_live_generation_that_fails_verify(
    paths, make_gen, monkeypatch, capsys
):
    """D1: fw engines status names the problem and the fix; the exit code stays 0."""
    import json

    _env(monkeypatch, paths)
    make_gen(
        "g1",
        {
            "genid": "g1",
            "groups": {"core": {"venv": "/nowhere", "tree_sha256": "0"}},
            "engines": {},
        },
    )
    store.set_current(paths, "g1")
    assert cli.main(["engines", "status"]) == 0
    cap = capsys.readouterr()
    out = json.loads(cap.out)
    assert out["live_verify"]["ok"] is False and out["live_verify"]["problems"]
    assert "g1 fails verify" in cap.err
    assert "fw engines use <a generation that verifies>" in cap.err
    assert "fw engines verify --generation <id>" in cap.err
    assert "fw engines sync --locked rebuilds it; then fw engines use g1" in cap.err


def test_engines_status_shows_a_healthy_live_generation(paths, make_gen, monkeypatch, capsys):
    import json

    _env(monkeypatch, paths)
    make_gen("g1")
    store.set_current(paths, "g1")
    assert cli.main(["engines", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["live_verify"] == {"ok": True, "problems": []}


def test_secrets_load_is_non_dumpable_before_it_reads_the_token(paths, monkeypatch):
    """The token passes through `fw secrets load`: no other process of its uid may read
    its memory, so it is non-dumpable before stdin is read."""
    import io

    order: list[str] = []
    monkeypatch.setattr(cli.hardening, "no_dumps", lambda: order.append("no_dumps") or True)

    class Stdin:
        @property
        def buffer(self):
            order.append("read")
            return io.BytesIO(b"ops_x")

    monkeypatch.setattr(cli.sys, "stdin", Stdin())
    monkeypatch.setattr(cli.control, "call", lambda *_a, **_k: {"ok": True})
    assert cli.main(["secrets", "load"]) == 0
    assert order == ["no_dumps", "read"]


def test_health_runs_the_browser_of_the_live_generation(paths, make_gen, monkeypatch, capsys):
    import json as json_mod

    from frankenweb.kinds import browsers

    doc = {
        "genid": "g1",
        "groups": {"core": {"venv": "/store/venv", "tree_sha256": "x"}},
        "engines": {},
        "browsers": {
            "path": "/store/browsers/k",
            "key": "k",
            "revisions": {},
            "entries": {"pw": {"kind": "playwright", "follows": "playwright==1", "install": []}},
        },
    }
    make_gen("g1", doc)
    store.set_current(paths, "g1")
    _env(monkeypatch, paths)
    seen = []
    monkeypatch.setattr(
        browsers,
        "health",
        lambda py, kind, genid, env: (
            seen.append((str(py), kind, genid, env["FW_STORE"])) or {"ok": True, "version": "160"}
        ),
    )
    assert cli.main(["engines", "health", "--browser", "pw"]) == 0
    assert seen == [("/store/venv/bin/python", "playwright", "g1", str(paths.store))]
    assert json_mod.loads(capsys.readouterr().out)["version"] == "160"
    monkeypatch.setattr(browsers, "health", lambda *a: {"ok": False, "detail": "no libs"})
    assert cli.main(["engines", "health", "--browser", "pw"]) == 1
    assert cli.main(["engines", "health", "--browser", "nope"]) != 0
