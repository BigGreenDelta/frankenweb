import os
import subprocess
import sys
import threading
import time
from unittest.mock import mock_open, patch

import pytest

from frankenweb import supervisor


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie counts as gone
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except FileNotFoundError, ProcessLookupError:
        # The child can be reaped even after open(), before read().
        return False


def test_alive_when_child_exits_during_stat_read() -> None:
    reader = mock_open()
    reader.return_value.read.side_effect = ProcessLookupError(3, "No such process")
    with patch("os.kill") as probe, patch("builtins.open", reader):
        assert not _alive(123)
    probe.assert_called_once_with(123, 0)
    reader.assert_called_once_with("/proc/123/stat")
    reader.return_value.read.assert_called_once_with()


@pytest.mark.parametrize(("state", "alive"), [("S", True), ("Z", False)])
def test_alive_checks_child_state(state: str, alive: bool) -> None:
    with patch("os.kill"), patch("builtins.open", mock_open(read_data=f"123 (child) {state} 1")):
        assert _alive(123) is alive


@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_alive_propagates_other_stat_errors(error: type[OSError]) -> None:
    reader = mock_open()
    reader.return_value.read.side_effect = error
    with patch("os.kill"), patch("builtins.open", reader), pytest.raises(error):
        _alive(123)


def test_alive_rejects_truncated_stat() -> None:
    with patch("os.kill"), patch("builtins.open", mock_open(read_data="123 (child)")):
        with pytest.raises(IndexError):
            _alive(123)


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


def test_a_second_start_does_not_start_the_child_again():
    """A control command starts the core while run() still waits for op."""
    starts = []
    m = supervisor.Managed(
        "once",
        make_argv=lambda: [sys.executable, "-c", "import time; time.sleep(60)"],
        make_env=lambda: supervisor.least_env(("PATH",)),
        on_start=starts.append,
    )
    m.start()
    try:
        first = m._thread
        m.start()
        assert m._thread is first
        assert _wait_for(lambda: starts)
        m.start()
        assert m._thread is first and len(starts) == 1
        m.restart()  # a stopped one starts again
        assert m._thread is not first
        assert _wait_for(lambda: len(starts) == 2)
    finally:
        m.stop()


def test_stop_interrupts_backoff_without_another_launch(monkeypatch):
    attempts = 0
    waiting = threading.Event()

    def fail() -> list[str]:
        nonlocal attempts
        attempts += 1
        raise OSError("failed start")

    m = supervisor.Managed("bad", fail, dict, max_starts=2, backoff_s=(3.0,))
    wait = m._stop.wait

    def observe(delay: float) -> bool:
        if delay == 3.0:
            waiting.set()
        return wait(delay)

    monkeypatch.setattr(m._stop, "wait", observe)
    m.start()
    try:
        assert waiting.wait(5)
    finally:
        start = time.monotonic()
        m.stop()
    assert time.monotonic() - start < 1
    assert attempts == 1 and m.state == "stopped"
    assert m._thread and not m._thread.is_alive()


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


def _wait_for(pred, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_flapping_child_goes_down():
    """F6: healthy, then crashes, again and again: the restart limit still trips."""
    m = supervisor.Managed(
        "flap",
        make_argv=lambda: [sys.executable, "-c", "import time; time.sleep(0.6)"],
        make_env=lambda: {},
        health=lambda: True,
        max_starts=3,
        backoff_s=(0.05,),
    )
    m.start()
    try:
        assert _wait_for(lambda: m.state == "down")
        assert m.failed_starts >= 3
    finally:
        m.stop()


def test_never_healthy_child_is_replaced_then_down():
    """F7: running but never healthy is a failed start after start_timeout_s."""
    m = supervisor.Managed(
        "hung",
        make_argv=lambda: [sys.executable, "-c", "import time; time.sleep(60)"],
        make_env=lambda: {},
        health=lambda: False,
        max_starts=2,
        backoff_s=(0.05,),
        start_timeout_s=0.5,
    )
    m.start()
    try:
        assert _wait_for(lambda: m.state == "down")
        assert "never healthy" in m.last_error
    finally:
        m.stop()


def test_start_errors_of_any_kind_are_failed_starts():
    """F8: a KeyError from make_argv must not kill the supervisor thread."""
    closed = []

    def fds():
        r, w = os.pipe()
        os.close(w)
        closed.append(r)
        return [r]

    def argv():
        raise KeyError("groups")

    m = supervisor.Managed(
        "broken",
        make_argv=argv,
        make_env=lambda: {},
        make_fds=fds,
        max_starts=2,
        backoff_s=(0.05,),
    )
    m.start()
    try:
        assert _wait_for(lambda: m.state == "down")
        assert "KeyError" in m.last_error
        for fd in closed:  # the fds from make_fds were closed
            try:
                os.fstat(fd)
                raise AssertionError(f"fd {fd} still open")
            except OSError:
                pass
    finally:
        m.stop()


PARENT = """
import sys, time
sys.path.insert(0, {src!r})
from frankenweb import supervisor
p = supervisor.spawn([sys.executable, "-c", "import time; time.sleep(60)"], {{}})
print(p.pid, flush=True)
time.sleep(60)
"""


def test_child_dies_with_its_parent():
    """PDEATHSIG (mutation M2): SIGKILL of the parent takes the child."""
    from pathlib import Path

    src = str(Path(__file__).parent.parent / "src")
    parent = subprocess.Popen(
        [sys.executable, "-c", PARENT.format(src=src)], stdout=subprocess.PIPE
    )
    assert parent.stdout is not None
    child = int(parent.stdout.readline())
    parent.kill()
    parent.wait()

    def gone() -> bool:
        try:
            with open(f"/proc/{child}/stat") as f:
                return f.read().split(")")[-1].split()[0] == "Z"
        except FileNotFoundError, ProcessLookupError:
            return True

    assert _wait_for(gone, 10)
