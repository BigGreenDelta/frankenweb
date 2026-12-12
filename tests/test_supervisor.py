import os
import subprocess
import sys
import time

from frankenweb import supervisor


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie counts as gone
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except FileNotFoundError:
        return False


def test_child_gets_least_env_and_own_group(monkeypatch):
    monkeypatch.setenv("SECRET_THING", "x")
    env = supervisor.least_env(("PATH",), {"FW_X": "1"})
    assert "SECRET_THING" not in env and env["FW_X"] == "1"
    proc = supervisor.spawn(
        [sys.executable, "-c", "import os,sys; print(os.getpgid(0), sorted(os.environ))"],
        env,
        stdout=subprocess.PIPE,
    )
    out, _ = proc.communicate(timeout=10)
    pgid, keys = out.decode().split(" ", 1)
    assert int(pgid) == proc.pid  # its own process group
    assert "SECRET_THING" not in keys


def test_kill_group_takes_grandchildren():
    code = (
        "import subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "print(p.pid, flush=True); time.sleep(60)"
    )
    proc = supervisor.spawn(
        [sys.executable, "-c", code], supervisor.least_env(("PATH",)), stdout=subprocess.PIPE
    )
    assert proc.stdout is not None
    grandchild = int(proc.stdout.readline())
    assert _alive(grandchild)
    supervisor.kill_group(proc, grace_s=2)
    deadline = time.time() + 5
    while _alive(grandchild) and time.time() < deadline:
        time.sleep(0.1)
    assert not _alive(grandchild)


def test_failing_child_goes_down_after_max_starts():
    m = supervisor.Managed(
        "bad",
        make_argv=lambda: [sys.executable, "-c", "raise SystemExit(3)"],
        make_env=lambda: supervisor.least_env(("PATH",)),
        backoff_s=(0.05,),
        max_starts=3,
    )
    m.start()
    deadline = time.time() + 10
    while m.state != "down" and time.time() < deadline:
        time.sleep(0.05)
    assert m.state == "down"
    assert m.failed_starts == 3 and "exited with 3" in m.last_error
    m.stop()


def test_healthy_child_is_up_and_stops():
    m = supervisor.Managed(
        "good",
        make_argv=lambda: [sys.executable, "-c", "import time; time.sleep(60)"],
        make_env=lambda: supervisor.least_env(("PATH",)),
        health=lambda: True,
    )
    m.start()
    deadline = time.time() + 10
    while m.state != "up" and time.time() < deadline:
        time.sleep(0.05)
    assert m.state == "up"
    pid = m.status()["pid"]
    assert pid and _alive(pid)
    m.stop()
    assert m.state == "stopped" and not _alive(pid)
