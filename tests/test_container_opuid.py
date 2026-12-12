"""The op uid gate, against the built image (marker `container`).

A browser runs under the core's uid (fw). During an op call the service account
token sits in op's environment, so no fw process may be able to read
/proc/<op>/environ. The image installs op setuid to its own user (fwop): the
exec makes op non-dumpable, and its effective uid is not fw.

The probe runs as fw with no capabilities, like the core. It starts opreap the
way the core does (token frame on stdin) around a stand-in for op: a copy of
sleep with op's owner and mode, so the call stays open while the probe reads.
Two controls make a pass mean something: root with SYS_PTRACE finds the canary
in the same process (the token is there), and the same probe reads it from a
stand-in without the setuid bit (op under the core's uid, as before the gate).
"""

import json
import secrets
import time

import pytest
from test_container import Stack, rt_run

pytestmark = pytest.mark.container

FW_UID = "10001"
FWOP_UID = "10002"
STANDINS = "/usr/local/libexec/fwtest"

PROBE = r"""
import json, os, subprocess, sys, time
from frankenweb import opreap, secrets
standin, canary, out, hold = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
p = subprocess.Popen(
    [*secrets.opreap_python(), "-m", "frankenweb.opreap", str(os.getpid()), "60", standin, "60"],
    stdin=subprocess.PIPE,
    start_new_session=True,
)
p.stdin.write(secrets.frame(canary.encode()))
p.stdin.close()
child = None
deadline = time.monotonic() + 15
while child is None and time.monotonic() < deadline:
    kids = opreap.children(p.pid)
    child = kids[0] if kids else None
    time.sleep(0.05)
res = {"opreap": p.pid, "child": child, "self_uid": os.getuid()}
res["self_capeff"] = [l.split()[1] for l in open("/proc/self/status") if l.startswith("CapEff:")][0]
if child is not None:
    res["uids"] = [l.split()[1:] for l in open(f"/proc/{child}/status") if l.startswith("Uid:")][0]
    for name, pid in (("read", child), ("read_opreap", p.pid)):
        try:
            env = open(f"/proc/{pid}/environ", "rb").read()
            res[name] = "ok"
            res[name + "_canary"] = canary.encode() in env
        except PermissionError:
            res[name] = "EACCES"
        except OSError as exc:
            res[name] = type(exc).__name__
with open(out + ".tmp", "w") as f:
    json.dump(res, f)
os.rename(out + ".tmp", out)
time.sleep(hold)
p.terminate()
p.wait(15)
"""


@pytest.fixture(scope="module")
def stack():
    s = Stack()
    try:
        s.up()
        s.exec(
            "sh",
            "-c",
            f"mkdir -p {STANDINS}"
            f" && install -o fwop -g fw -m 4750 /usr/bin/sleep {STANDINS}/op-setuid"
            f" && install -o fw -g fw -m 0755 /usr/bin/sleep {STANDINS}/op-plain",
            user="0",
        )
        yield s
    finally:
        s.down()


def _probe(stack: Stack, standin: str, canary: str, hold: float) -> dict:
    out = f"/tmp/probe-{secrets.token_hex(4)}.json"  # noqa: S108 - inside the test container
    rt_run(
        "exec",
        "-d",
        "--user",
        "fw",
        stack.tag,
        "/opt/fw/bin/python",
        "-I",
        "-c",
        PROBE,
        f"{STANDINS}/{standin}",
        canary,
        out,
        str(hold),
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        done = stack.exec("cat", out, check=False, user="0")
        if done.returncode == 0 and done.stdout:
            return json.loads(done.stdout)
        time.sleep(0.2)
    raise AssertionError(f"the probe wrote nothing:\n{stack.logs()}")


def _status(stack: Stack, pid: int | str) -> dict[str, list[str]]:
    text = stack.exec("cat", f"/proc/{pid}/status", user="0").stdout.decode()
    return {ln.split(":")[0]: ln.split()[1:] for ln in text.splitlines() if ":" in ln}


def test_image_installs_op_setuid_to_its_own_user(stack):
    got = stack.exec("stat", "-c", "%U %G %a", "/usr/local/bin/op").stdout.decode().split()
    assert got == ["fwop", "fw", "4750"]
    assert stack.exec("id", "-u").stdout.decode().strip() == FW_UID  # the image's user


def test_launcher_and_core_run_as_fw_without_capabilities(stack):
    pids = stack.exec(
        "sh",
        "-c",
        "for p in /proc/[0-9]*; do"
        " if tr '\\0' ' ' < $p/cmdline 2>/dev/null | grep -qE 'fw-launcher|frankenweb.core';"
        " then echo ${p#/proc/}; fi; done",
        user="0",
    ).stdout.split()
    assert len(pids) >= 2, "launcher and core not found"
    for pid in pids:
        st = _status(stack, pid.decode())
        assert st["Uid"] == [FW_UID] * 4, pid
        assert st["CapEff"] == ["0000000000000000"], pid


def test_core_uid_cannot_read_ops_environment_during_a_call(stack):
    canary = f"ops_CANARY{secrets.token_hex(16)}"
    res = _probe(stack, "op-setuid", canary, hold=10)
    # The probe has the core's credentials: uid fw, no capabilities.
    assert res["self_uid"] == int(FW_UID)
    assert res["self_capeff"] == "0000000000000000"
    assert res["child"], "the stand-in did not start"
    # Real uid fw (the caller), effective, saved and fs uid fwop.
    assert res["uids"] == [FW_UID, FWOP_UID, FWOP_UID, FWOP_UID]
    assert res["read"] == "EACCES", res
    assert res["read_opreap"] == "EACCES", res  # opreap: non-dumpable, and no token in its env
    # Control 1: the token is in that process's environment (root with SYS_PTRACE).
    env = stack.exec("cat", f"/proc/{res['child']}/environ", user="0").stdout
    assert canary.encode() in env
    opreap_env = stack.exec("cat", f"/proc/{res['opreap']}/environ", user="0").stdout
    assert canary.encode() not in opreap_env


def test_the_probe_reads_the_token_from_op_under_the_core_uid(stack):
    """Control 2: without the setuid bit (op under fw, as before the gate) the same
    probe reads the token. This is the mutant the gate kills."""
    canary = f"ops_CANARY{secrets.token_hex(16)}"
    res = _probe(stack, "op-plain", canary, hold=0)
    assert res["uids"] == [FW_UID] * 4
    assert res["read"] == "ok" and res["read_canary"] is True, res


def test_the_real_op_runs_setuid_and_reaches_its_token_check(stack):
    """op under fwop starts, finds its config dir and rejects the canary token: a
    setup problem (config dir, permissions) would show as a different error."""
    canary = f"ops_CANARY{secrets.token_hex(16)}"
    stack.exec("fw", "secrets", "load", stdin=canary.encode())
    out = json.loads(stack.exec("fw", "secrets", "status", "--check", check=False).stdout)
    op = json.dumps(out.get("op"))
    print("op with a canary token said:", op)
    assert "op whoami failed" in op or "error" in op.lower()
    for bad in ("permission denied", "operation not permitted", "not owned"):
        assert bad not in op.lower(), op
    assert canary not in op
    stack.exec("fw", "secrets", "lock")
