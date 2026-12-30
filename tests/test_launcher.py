import os
import sys
import threading
import time
from pathlib import Path

import pytest

from frankenweb import control
from frankenweb.launcher import Launcher

CHILD = """
import os, sys
sys.path.insert(0, {src!r})
from frankenweb.secrets import read_frame
fd = int(os.environ["FW_TOKEN_FD"])
out = open({out!r}, "a", buffering=1)
out.write("argv-clean %s\\n" % (not any("ops_" in a for a in sys.argv)))
while True:
    got = read_frame(fd)
    if got is None:
        break
    env_clean = not any("ops_" in v for v in os.environ.values())
    out.write("frame %d env-clean %s\\n" % (len(got), env_clean))
"""


def _wait(pred, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_token_reaches_child_over_pipe_only(paths, tmp_path):
    out = tmp_path / "child.log"
    src = str(Path(__file__).parent.parent / "src")
    script = tmp_path / "child.py"
    script.write_text(CHILD.format(src=src, out=str(out)))
    launcher = Launcher(paths, "127.0.0.1", 0, child_argv=[sys.executable, str(script)])
    stop = threading.Event()
    t = threading.Thread(target=launcher.run, args=(stop,), daemon=True)
    t.start()
    try:
        assert _wait(lambda: paths.control_sock.exists() and out.exists())
        assert (paths.control_sock.stat().st_mode & 0o777) == 0o600
        assert control.call(paths.control_sock, {"cmd": "status"})["sessions"] == "locked"
        reply = control.call(paths.control_sock, {"cmd": "token"}, payload=b"cn_testtoken\r\n")
        assert reply == {"ok": True, "sessions": "unlocked"}
        assert _wait(lambda: "frame 12 env-clean True" in out.read_text())
        assert control.call(paths.control_sock, {"cmd": "status"})["sessions"] == "unlocked"
        bad = control.call(paths.control_sock, {"cmd": "token"}, payload=b"not a token")
        assert not bad["ok"] and "not a 1Password token" in bad["error"]
        control.call(paths.control_sock, {"cmd": "lock"})
        assert _wait(lambda: "frame 0 env-clean True" in out.read_text())
        assert "argv-clean True" in out.read_text()
        assert "cn_testtoken" not in out.read_text()
        # a restarted child gets the token again on its new pipe
        control.call(paths.control_sock, {"cmd": "token"}, payload=b"cn_again")
        control.call(paths.control_sock, {"cmd": "restart"})
        assert _wait(lambda: out.read_text().count("frame 8 env-clean True") >= 2)
    finally:
        stop.set()
        t.join(timeout=20)
    assert not t.is_alive()


ORPHAN = """
import ctypes, os, sys, time
sys.path.insert(0, {src!r})
from frankenweb.launcher import Launcher
from frankenweb.paths import resolve
ctypes.CDLL("libc.so.6").prctl(36, 1, 0, 0, 0)  # what run() does with subreaper=True
if os.fork() == 0:  # a core-like child whose own child is orphaned
    if os.fork() == 0:
        os.setsid()
        os.environ["CANARY"] = "1"
        time.sleep(60)
        os._exit(0)
    os._exit(0)
time.sleep(0.5)
os.wait()
launcher = Launcher(resolve(), "127.0.0.1", 0, subreaper=True)
print(len(launcher.reap_orphans()), flush=True)
print(len(launcher.reap_orphans()), flush=True)
"""


def test_launcher_kills_orphans_the_core_leaves(paths, tmp_path, monkeypatch):
    import subprocess

    src = str(Path(__file__).parent.parent / "src")
    for k in ("store", "run", "data", "cache"):
        monkeypatch.setenv(f"FW_{k.upper()}", str(getattr(paths, k)))
    out = subprocess.run(
        [sys.executable, "-c", ORPHAN.format(src=src)], capture_output=True, timeout=30, check=True
    ).stdout.split()
    assert out == [b"1", b"0"]


def test_token_length_is_bounded(paths):
    import socket

    import pytest

    launcher = Launcher(paths, "127.0.0.1", 0)
    a, b = socket.socketpair()
    with a, b, pytest.raises(ValueError, match="out of range"):
        launcher._dispatch({"cmd": "token", "len": 10**9}, a, b"")


def test_lock_wipes_the_token_buffer(paths):
    import socket

    launcher = Launcher(paths, "127.0.0.1", 0)
    a, b = socket.socketpair()
    with a, b:
        launcher._dispatch({"cmd": "token", "len": 9}, a, b"cnx_abcde")
        held = launcher._token
        assert held == bytearray(b"cnx_abcde")
        launcher._dispatch({"cmd": "lock"}, a, b"")
    assert held == bytearray(9) and launcher._token is None


def test_secret_like_variables_do_not_reach_the_core(paths, monkeypatch):
    monkeypatch.setenv("UV_INDEX_PRIVATE_PASSWORD", "hunter2")
    monkeypatch.setenv("MISE_GITHUB_TOKEN", "ghp_x")
    monkeypatch.setenv("UV_NO_PROGRESS", "1")
    launcher = Launcher(paths, "127.0.0.1", 0)
    launcher._rfd = 99
    env = launcher._env()
    assert "UV_INDEX_PRIVATE_PASSWORD" not in env and "MISE_GITHUB_TOKEN" not in env
    assert env["UV_NO_PROGRESS"] == "1"


def _live_gen_with_venv(paths, make_gen) -> tuple[Launcher, Path]:
    import json

    from frankenweb import store
    from frankenweb.util import tree_sha256

    venv = paths.store / "engines" / "group-core" / "k"
    (venv / "bin").mkdir(parents=True)
    make_gen("g1")
    py = Path(store.resolved(paths, "g1")["python"]["path"])
    (venv / "bin" / "python").symlink_to(py / "bin" / "python3.14")
    doc = store.resolved(paths, "g1")
    doc["groups"] = {"core": {"venv": str(venv), "tree_sha256": tree_sha256(venv)}}
    (paths.gen_dir / "g1" / "resolved.json").write_text(json.dumps(doc))
    store.set_current(paths, "g1")
    return Launcher(paths, "127.0.0.1", 0), venv


def test_core_never_starts_from_a_changed_generation(paths, make_gen):
    """F5: the launcher verifies the live generation before it starts the core."""
    import pytest

    launcher, venv = _live_gen_with_venv(paths, make_gen)
    argv = launcher._argv()
    assert "--require-mcp-handoff" in argv
    assert argv[0] == str(venv / "bin" / "python") and "-P" in argv
    assert launcher.live_verify == {"generation": "g1", "ok": True, "problems": []}
    (venv / "bin" / "planted.py").write_text("x")
    with pytest.raises(OSError, match="failed verify"):
        launcher._argv()


def test_pointer_only_use_leaves_the_file_check_to_the_launcher(
    paths, make_gen, monkeypatch, capsys
):
    """With no launcher running, use hashes nothing; the launcher then refuses the change."""
    from frankenweb import cli, store, util

    launcher, venv = _live_gen_with_venv(paths, make_gen)
    (paths.store / "current").unlink()
    (venv / "bin" / "planted.py").write_text("x")
    for k in ("defaults", "local", "store", "cache", "data", "run"):
        monkeypatch.setenv(f"FW_{k.upper()}", str(getattr(paths, k)))

    def hashed(*_a, **_k):
        raise AssertionError("a pointer-only switch must not hash")

    with monkeypatch.context() as m:
        m.setattr(store, "verify", hashed)
        m.setattr(util, "sha256_file", hashed)
        assert cli.main(["engines", "use", "g1"]) == 0
    assert "the files are checked when it starts" in capsys.readouterr().out
    assert store.read_pointer(paths, "current") == "g1"
    with pytest.raises(OSError, match="failed verify"):
        launcher._argv()


def test_use_through_the_launcher_refuses_a_changed_generation_before_the_restart(
    paths, make_gen, monkeypatch
):
    import json
    import socket

    from frankenweb import store

    launcher, venv = _live_gen_with_venv(paths, make_gen)
    make_gen("g2", {**store.resolved(paths, "g1"), "genid": "g2"})
    restarts = []
    monkeypatch.setattr(launcher.core, "restart", lambda: restarts.append(1))

    def use(target: str) -> dict:
        a, b = socket.socketpair()
        with a, b:
            b.sendall(json.dumps({"cmd": "use", "target": target}).encode() + b"\n")
            launcher.handle(a)
            return json.loads(b.recv(4096))

    (venv / "bin" / "planted.py").write_text("x")
    reply = use("g2")
    assert not reply["ok"] and "failed verify" in reply["error"]
    assert restarts == [] and store.read_pointer(paths, "current") == "g1"
    (venv / "bin" / "planted.py").unlink()
    assert use("g2") == {"ok": True, "generation": "g2"}
    assert restarts == [1]


def test_a_live_generation_that_fails_verify_shows_in_status_and_log(paths, make_gen, caplog):
    """D1: sync exits 0 and leaves it live; the launcher's log and status surface it."""
    import socket

    import pytest

    launcher, venv = _live_gen_with_venv(paths, make_gen)
    (venv / "bin" / "planted.py").write_text("x")
    with caplog.at_level("ERROR", logger="frankenweb.launcher"), pytest.raises(OSError):
        launcher._argv()
    assert "live generation g1 fails verify" in caplog.text
    assert "fw engines use <a generation that verifies>" in caplog.text
    assert "fw engines verify --generation <id>" in caplog.text  # status checks only the live one
    assert "fw engines sync --locked rebuilds it; then fw engines use g1" in caplog.text
    a, b = socket.socketpair()
    try:
        lv = launcher._dispatch({"cmd": "status"}, a, b"")["live_verify"]
    finally:
        a.close()
        b.close()
    assert lv["generation"] == "g1" and lv["ok"] is False
    assert any("venv changed" in p for p in lv["problems"])


def test_token_never_reaches_the_log(paths, caplog, capsys):
    """Mutation M17 (hosted): no log record or stderr line carries the token."""
    import logging
    import socket

    caplog.set_level(logging.DEBUG)
    launcher = Launcher(paths, "127.0.0.1", 0)
    r, w = os.pipe()
    launcher._wfd = w
    a, b = socket.socketpair()
    with a, b:
        launcher._dispatch({"cmd": "token", "len": 16}, a, b"cnx_logcanary123")
        launcher._dispatch({"cmd": "status"}, a, b"")
        launcher._dispatch({"cmd": "lock"}, a, b"")
    os.close(r)
    os.close(w)
    out = capsys.readouterr()
    assert "logcanary" not in caplog.text + out.out + out.err


def test_core_reads_no_bytecode_it_did_not_compile(paths):
    """F3: the private pycache prefix is emptied before every start and never written."""
    launcher = Launcher(paths, "127.0.0.1", 0)
    launcher._rfd = 99
    planted = paths.run / "pycache" / "x" / "mod.cpython-314.pyc"
    planted.parent.mkdir(parents=True)
    planted.write_bytes(b"planted")
    env = launcher._env()
    assert env["PYTHONPYCACHEPREFIX"] == str(paths.run / "pycache")
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert not planted.exists()


def test_run_dir_with_a_missing_grandparent_is_created(tmp_path):
    """Nit: FW_RUN may sit below directories that do not exist yet."""
    from frankenweb.launcher import secure_run_dir

    run = tmp_path / "a" / "b" / "run"
    secure_run_dir(run)
    assert run.is_dir() and (run.stat().st_mode & 0o777) == 0o700


def test_the_launcher_keeps_the_connect_token_only(paths, monkeypatch):
    import socket

    monkeypatch.setenv("FW_OP_CONNECT_HOST", "https://connect.example")
    launcher = Launcher(paths, "127.0.0.1", 0)
    assert launcher.status()["connect"] == "missing"
    a, b = socket.socketpair()
    with a, b:
        payload = b"conn_fghij\r\n"
        launcher._dispatch({"cmd": "token", "len": len(payload)}, a, payload)
        assert launcher._token == bytearray(b"conn_fghij")
        status = launcher.status()
        assert (status["sessions"], status["connect"]) == ("unlocked", "loaded")
        launcher._dispatch({"cmd": "token", "len": 10}, a, b"conn_klmno")
        assert launcher._token == bytearray(b"conn_klmno")
        # A service account token is refused, alone or before a Connect token; the
        # loaded token stays.
        with pytest.raises(ValueError, match="service account token"):
            launcher._dispatch({"cmd": "token", "len": 9}, a, b"ops_abcde")
        with pytest.raises(ValueError, match="not a 1Password token"):
            launcher._dispatch({"cmd": "token", "len": 20}, a, b"ops_abcde\nconn_fghij")
        assert launcher._token == bytearray(b"conn_klmno")
    monkeypatch.delenv("FW_OP_CONNECT_HOST")
    assert launcher.status()["connect"] == "off"
    # The staging child reads through Connect too: the host passes, the token does not.
    monkeypatch.setenv("FW_OP_CONNECT_HOST", "https://connect.example")
    assert launcher._stage_env(paths)["FW_OP_CONNECT_HOST"] == "https://connect.example"
