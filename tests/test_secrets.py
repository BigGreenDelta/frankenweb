import os
import secrets as stdlib_secrets
import sys
from pathlib import Path

import pytest

from frankenweb import secrets


def test_frames_over_a_pipe():
    r, w = os.pipe()
    os.write(w, secrets.frame(b"ops_abc") + secrets.frame(b""))
    os.close(w)
    assert secrets.read_frame(r) == b"ops_abc"
    assert secrets.read_frame(r) == b""
    assert secrets.read_frame(r) is None
    os.close(r)


@pytest.mark.parametrize("raw", [b"", b"  \r\n", b"ops abc", "ops_é".encode(), b"x" * 20000])
def test_clean_token_rejects(raw):
    with pytest.raises(ValueError, match="not a service account token"):
        secrets.clean_token(raw)


def test_clean_token_strips_bom_and_newline():
    assert secrets.clean_token(b"\xef\xbb\xbfops_abc\r\n") == b"ops_abc"


def test_holder_puts_token_only_into_op_env(monkeypatch):
    monkeypatch.delenv(secrets.TOKEN_ENV, raising=False)
    h = secrets.TokenHolder()
    with pytest.raises(secrets.SessionLocked):
        h.op_env()
    h.set(b"ops_canary")
    env = h.op_env()
    assert env[secrets.TOKEN_ENV] == "ops_canary"
    assert os.environ.get(secrets.TOKEN_ENV) is None  # never put into our own environment
    h.set(None)
    assert not h.loaded


def test_op_daemon_does_not_outlive_the_call(tmp_path, monkeypatch):
    """op forks a daemon that inherits the token: run_op must not leave it running."""
    canary = f"ops_{stdlib_secrets.token_hex(16)}"
    log = tmp_path / "pids.log"
    fake = tmp_path / "op"
    fake.write_text(
        FAKE_OP.format(python=sys.executable, log=str(log), canary=canary).replace(
            "time.sleep(3)\n", "time.sleep(0.3)\n"
        )
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    h = secrets.TokenHolder()
    h.set(canary.encode())
    assert h.run_op(["whoami"]) == b"ok\n"
    lines = log.read_text().splitlines()
    assert [ln.split()[0] for ln in lines] == ["op", "daemon"]
    assert all(ln.endswith("yes") for ln in lines)  # both held the token
    assert not any(_alive(int(ln.split()[1])) for ln in lines)


def test_op_timeout_is_reported(tmp_path, monkeypatch):
    fake = tmp_path / "op"
    fake.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(secrets, "OP_TIMEOUT_S", 1)
    h = secrets.TokenHolder()
    h.set(b"ops_canary")
    with pytest.raises(secrets.OpError, match="timed out"):
        h.run_op(["whoami"])


def test_holder_follows_pipe():
    r, w = os.pipe()
    h = secrets.TokenHolder()
    t = h.follow(r)
    os.write(w, secrets.frame(b"ops_one"))
    os.close(w)
    t.join(timeout=5)
    assert h.loaded


def test_read_refuses_non_op_refs():
    h = secrets.TokenHolder()
    h.set(b"ops_x")
    with pytest.raises(secrets.OpError):
        h.read("file:///etc/passwd")


def test_locked_wins_over_missing_op(monkeypatch):
    monkeypatch.setattr(secrets.shutil, "which", lambda _name: None)
    h = secrets.TokenHolder()
    with pytest.raises(secrets.SessionLocked):
        h.whoami()
    h.set(b"ops_x")
    with pytest.raises(secrets.OpError, match="not installed"):
        h.whoami()


CORE_SCRIPT = """
import os, sys
from frankenweb import secrets
h = secrets.TokenHolder()
h.set(sys.argv[1].encode())
print("ready", flush=True)
try:
    h.run_op(["whoami"])
except secrets.OpError:
    pass
"""


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError, ProcessLookupError:
        return False


def _reported(log: Path) -> list[int]:
    """Pids the fake op and its daemon reported (each line also says if it held the canary).

    The fake reports for itself: that tells exactly when both are up, so the signal
    lands mid-call, and it does not depend on reading /proc/<pid>/environ."""
    pids = []
    for line in log.read_text().splitlines() if log.exists() else []:
        pids.append(int(line.split()[1]))
    return pids


FAKE_OP = """#!{python}
import os, sys, time
def report(role):
    with open({log!r}, "a") as f:
        held = "yes" if os.environ.get("OP_SERVICE_ACCOUNT_TOKEN") == {canary!r} else "no"
        f.write(f"{{role}} {{os.getpid()}} {{held}}\\n")
report("op")
if os.fork() == 0:
    os.setsid()
    report("daemon")
    time.sleep(120)
    os._exit(0)
time.sleep(3)
print("ok")
"""


@pytest.mark.parametrize("how", ["group-term", "core-kill", "normal"])
def test_no_token_holder_survives_a_signalled_core(tmp_path, how):
    """The core's process group is signalled mid-call (generation flip, restart,
    health kill, OOM): op's setsid daemon must not keep the token."""
    import signal
    import subprocess
    import time

    canary = f"ops_{stdlib_secrets.token_hex(16)}"
    log = tmp_path / "pids.log"
    fake = tmp_path / "op"
    fake.write_text(FAKE_OP.format(python=sys.executable, log=str(log), canary=canary))
    fake.chmod(0o755)
    core = subprocess.Popen(
        [sys.executable, "-c", CORE_SCRIPT, canary],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        stdout=subprocess.PIPE,
        start_new_session=True,  # like supervisor.spawn
    )
    assert core.stdout is not None
    core.stdout.readline()
    deadline = time.monotonic() + 10
    while len(_reported(log)) < 2 and time.monotonic() < deadline:  # op, daemon
        time.sleep(0.05)
    pids = _reported(log)
    assert len(pids) == 2 and all(_alive(p) for p in pids)
    assert all(line.endswith("yes") for line in log.read_text().splitlines())
    if how == "group-term":  # supervisor.kill_group
        os.killpg(core.pid, signal.SIGTERM)
        try:
            core.wait(5)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(core.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif how == "core-kill":
        core.kill()
    core.wait(30)
    deadline = time.monotonic() + 2  # well inside op's own 3 s: only a reap ends them this soon
    while any(_alive(p) for p in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    left = [p for p in pids if _alive(p)]
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert left == []


def test_redact_drops_the_token_and_pieces_of_it():
    token = "ops_" + "abcdefghijklmnopqrstuvwxyz0123456789"
    msg = f"[ERROR] bad token {token} near ...mnopqrstuv..."
    out = secrets.redact(msg, token)
    assert token not in out and "mnopqrst" not in out and "<token>" in out
    assert secrets.redact("op whoami: signin failed", token) == "op whoami: signin failed"


def test_holder_wipes_the_old_token():
    h = secrets.TokenHolder()
    h.set(b"ops_first")
    held = h._token
    h.set(None)
    assert held == bytearray(9)


def test_no_dumps_in_a_child():
    import subprocess

    code = (
        "import ctypes, resource; from frankenweb import hardening\n"
        "assert hardening.no_dumps()\n"
        "dumpable = ctypes.CDLL('libc.so.6').prctl(3, 0, 0, 0, 0)\n"
        "print(resource.getrlimit(resource.RLIMIT_CORE), dumpable)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, check=True, timeout=30)
    assert out.stdout.split() == [b"(0,", b"0)", b"0"]


def test_op_runs_with_cache_off(tmp_path, monkeypatch):
    seen = tmp_path / "seen"
    fake = tmp_path / "op"
    fake.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        f"open({str(seen)!r}, 'w').write(' '.join([os.environ['OP_CACHE'], *sys.argv[1:]]))\n"
        "print('ok')\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    h = secrets.TokenHolder()
    h.set(b"ops_x")
    assert h.run_op(["whoami"]) == b"ok\n"
    assert seen.read_text().split() == ["false", "--cache=false", "whoami"]


def test_opreap_never_touches_bytecode_in_the_store(tmp_path, monkeypatch):
    """opreap runs with -I, which ignores PYTHONPYCACHEPREFIX: the prefix goes in -X and
    -B stops writes, so the generation's tree hash stays valid."""
    import subprocess

    prefix = tmp_path / "pycache"
    monkeypatch.setattr(sys, "pycache_prefix", str(prefix))
    argv = secrets.opreap_python()
    assert argv[:3] == [sys.executable, "-I", "-B"]
    assert argv[3:] == ["-X", f"pycache_prefix={prefix}"]
    out = subprocess.run(
        [*argv, "-c", "import sys; print(sys.pycache_prefix, sys.dont_write_bytecode)"],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout.split()
    assert out == [str(prefix).encode(), b"True"]
