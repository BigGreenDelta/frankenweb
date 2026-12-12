import sys
import threading
import time
from pathlib import Path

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
        reply = control.call(paths.control_sock, {"cmd": "token"}, payload=b"ops_testtoken\r\n")
        assert reply == {"ok": True, "sessions": "unlocked"}
        assert _wait(lambda: "frame 13 env-clean True" in out.read_text())
        assert control.call(paths.control_sock, {"cmd": "status"})["sessions"] == "unlocked"
        bad = control.call(paths.control_sock, {"cmd": "token"}, payload=b"not a token")
        assert not bad["ok"] and "not a service account token" in bad["error"]
        control.call(paths.control_sock, {"cmd": "lock"})
        assert _wait(lambda: "frame 0 env-clean True" in out.read_text())
        assert "argv-clean True" in out.read_text()
        assert "ops_testtoken" not in out.read_text()
        # a restarted child gets the token again on its new pipe
        control.call(paths.control_sock, {"cmd": "token"}, payload=b"ops_again")
        control.call(paths.control_sock, {"cmd": "restart"})
        assert _wait(lambda: out.read_text().count("frame 9 env-clean True") >= 2)
    finally:
        stop.set()
        t.join(timeout=20)
    assert not t.is_alive()
