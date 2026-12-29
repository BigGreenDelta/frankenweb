"""The op uid gate, against the built image (marker `container`).

During an op call the Connect token sits in op's environment. The core
runs as root with the container's default capabilities (no CAP_SYS_PTRACE) and
the browsers run as fw with none, so neither may read /proc/<op>/environ. opreap
runs op as fwop. This stack mirrors compose: no added capabilities.

The probes run with the core's credentials (root, default capabilities) and the
browser's (fw, none). They start opreap the way the core does (token frame on
stdin) around a stand-in for op (sleep), so the call stays open while they read.
Two controls make a pass mean something: an exec with every capability finds
the canary in the same process (the token is there), and without the uid switch
(opreap started by fw, which cannot switch) the probe reads it.
"""

import json
import secrets
import time

import pytest
from test_container import Stack, rt_run

from frankenweb import secrets as secrets_mod

pytestmark = pytest.mark.container

FW_UID = "10001"
FWOP_UID = "10002"
NO_CAPS = "0000000000000000"

PROBE = r"""
import json, os, subprocess, sys, time
from frankenweb import opreap, secrets
canary, out, hold = sys.argv[1], sys.argv[2], float(sys.argv[3])
standin = "/usr/bin/sleep"
p = subprocess.Popen(
    [*secrets.opreap_python(), "-m", "frankenweb.opreap", str(os.getpid()), "60", standin, "60"],
    stdin=subprocess.PIPE,
    start_new_session=True,
)
p.stdin.write(secrets.frame(canary.encode()))
p.stdin.close()
child = None
deadline = time.monotonic() + 45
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
    s = Stack(caps=())
    try:
        s.up(label="opuid")
        yield s
    finally:
        s.down()


def _probe(stack: Stack, canary: str, hold: float, user: str = "") -> dict:
    """Start an opreap call as `user` (default root, like the core) and read the
    stand-in's environment as that same user, during the call."""
    out = f"/tmp/probe-{secrets.token_hex(4)}.json"  # noqa: S108 - inside the test container
    who = ["--user", user] if user else []
    rt_run(
        "exec",
        "-d",
        *who,
        stack.tag,
        "/opt/fw/bin/python",
        "-I",
        "-c",
        PROBE,
        canary,
        out,
        str(hold),
    )
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        done = stack.exec("cat", out, check=False)
        if done.returncode == 0 and done.stdout:
            return json.loads(done.stdout)
        time.sleep(0.2)
    raise AssertionError(f"the probe wrote nothing:\n{stack.logs()}")


def _status(stack: Stack, pid: int | str) -> dict[str, list[str]]:
    text = stack.exec("cat", f"/proc/{pid}/status").stdout.decode()
    return {ln.split(":")[0]: ln.split()[1:] for ln in text.splitlines() if ":" in ln}


def test_the_core_has_no_ptrace_capability(stack):
    code = (
        "import json, os\n"
        "out = {}\n"
        "for d in os.listdir('/proc'):\n"
        "    if not d.isdigit() or int(d) == os.getpid():\n"
        "        continue\n"
        "    try:\n"
        "        argv = open(f'/proc/{d}/cmdline', 'rb').read().split(b'\\0')\n"
        "        st = open(f'/proc/{d}/status').read().splitlines()\n"
        "        caps = [l.split()[1] for l in st if l.startswith('CapEff:')]\n"
        "    except OSError:\n"
        "        continue\n"
        "    if any(a.endswith(b'fw-launcher') or a == b'frankenweb.core' for a in argv):\n"
        "        out[d] = caps[0]\n"
        "print(json.dumps(out))\n"
    )
    found = json.loads(stack.exec("/opt/fw/bin/python", "-I", "-c", code).stdout)
    assert len(found) >= 2, f"launcher and core not found: {found}"
    for pid, caps in found.items():
        assert not int(caps, 16) & (1 << 19), (pid, caps)  # CAP_SYS_PTRACE


def test_core_browser_and_worker_uids_cannot_read_ops_environment_during_a_call(stack):
    canary = f"cn_CANARY{secrets.token_hex(16)}"
    res = _probe(stack, canary, hold=20)
    assert res["self_uid"] == 0  # the core's uid
    assert not int(res["self_capeff"], 16) & (1 << 19)  # and its capabilities
    assert res["child"], "the stand-in did not start"
    assert res["uids"] == [FWOP_UID] * 4  # op runs as fwop: real, effective, saved, fs
    assert res["read"] == "EACCES", res
    assert res["read_opreap"] == "EACCES", res  # opreap: non-dumpable
    child = res["child"]
    # The browser's uid: fw, no capabilities.
    browser = stack.exec(
        "/opt/fw/bin/python",
        "-I",
        "-c",
        "import sys\n"
        "caps = [l.split()[1] for l in open('/proc/self/status') if l.startswith('CapEff:')][0]\n"
        "try:\n"
        "    open(f'/proc/{sys.argv[1]}/environ', 'rb').read(); r = 'ok'\n"
        "except OSError as exc:\n"
        "    r = type(exc).__name__\n"
        "print(caps, r)",
        str(child),
        opts=("--user", "fw"),
    ).stdout.split()
    assert browser == [NO_CAPS.encode(), b"PermissionError"]
    # Control 1: the token is in that process's environment (every capability).
    env = stack.exec("cat", f"/proc/{child}/environ", opts=("--privileged",)).stdout
    assert canary.encode() in env
    opreap_env = stack.exec("cat", f"/proc/{res['opreap']}/environ", opts=("--privileged",)).stdout
    assert opreap_env and canary.encode() not in opreap_env
    # An engine process started the S2 way (engine_drop_argv, as root): not privileged,
    # cannot become fwop, cannot read op's environment. Controls: a root exec is
    # privileged, and a root process that switches to fwop (setpriv, then exec) reads
    # the token: why no engine may run as root.
    engine = (
        "import os, sys\n"
        "from frankenweb import secrets\n"
        "print(os.geteuid(), secrets.privilege_problem())\n"
        "try:\n"
        "    os.setuid(int(sys.argv[2])); r = 'setuid'\n"
        "except OSError as exc:\n"
        "    r = type(exc).__name__\n"
        "try:\n"
        "    open(f'/proc/{sys.argv[1]}/environ', 'rb').read()\n"
        "    r += ' read'\n"
        "except OSError as exc:\n"
        "    r += ' ' + type(exc).__name__\n"
        "print(r)"
    )
    argv = ["/opt/fw/bin/python", "-I", "-c", engine, str(child), FWOP_UID]
    dropped = stack.exec(*secrets_mod.engine_drop_argv(), *argv).stdout.decode().splitlines()
    assert dropped == ["10001 None", "PermissionError PermissionError"], dropped
    # Resolve the worker account inside the image, using the actual supervisor prefix.
    worker = (
        stack.exec(
            "/opt/fw/bin/python",
            "-I",
            "-c",
            "import os, sys; from frankenweb.workers.client import drop_argv; "
            "prefix, _ = drop_argv(); os.execvp(prefix[0], prefix + sys.argv[1:])",
            *argv,
        )
        .stdout.decode()
        .splitlines()
    )
    assert worker == ["10003 None", "PermissionError PermissionError"], worker
    privileged = "from frankenweb import secrets; print(secrets.privilege_problem())"
    as_root = stack.exec("/opt/fw/bin/python", "-I", "-c", privileged).stdout.decode()
    assert as_root.strip() == "runs as root", as_root
    reader = "import sys; print(sys.argv[2].encode() in open(sys.argv[1], 'rb').read())"
    to_fwop = ["setpriv", f"--reuid={FWOP_UID}", f"--regid={FWOP_UID}", "--clear-groups"]
    became = stack.exec(
        *to_fwop, "/opt/fw/bin/python", "-I", "-c", reader, f"/proc/{child}/environ", canary
    ).stdout.decode()
    assert became.strip() == "True", became


def test_without_the_uid_switch_the_probe_reads_the_token(stack):
    """Control 2: started by fw (who cannot switch uids), opreap runs the stand-in
    under the caller's own uid, as before the gate, and the same probe reads the
    token. This is the mutant the gate kills."""
    canary = f"cn_CANARY{secrets.token_hex(16)}"
    res = _probe(stack, canary, hold=0, user="fw")
    assert res["uids"] == [FW_UID] * 4
    assert res["read"] == "ok" and res["read_canary"] is True, res


def test_the_real_op_runs_as_fwop_and_reaches_its_token_check(stack):
    """op as fwop starts, finds its config and temporary dirs and tries Connect with
    the canary token: a setup problem (dirs, permissions) shows as a different error."""
    canary = f"cn_CANARY{secrets.token_hex(16)}"
    read = (
        "import os, sys\n"
        "from frankenweb import optool, paths\n"
        "from frankenweb.secrets import OpError, TokenHolder\n"
        # The core's PATH, which the launcher ends with op's folder.
        "os.environ['PATH'] += f':{optool.folder(paths.resolve().store)}'\n"
        "h = TokenHolder()\n"
        "h.set(sys.argv[1].encode())\n"
        "try:\n"
        "    h.read('op://vault/item/field')\n"
        "    print('read ok')\n"
        "except OpError as exc:\n"
        "    print(exc)\n"
    )
    op = stack.exec("/opt/fw/bin/python", "-I", "-c", read, canary).stdout.decode()
    print("op with a canary token said:", op)
    assert op.startswith("op read failed"), op
    for bad in ("permission denied", "operation not permitted", "not owned", "safely access"):
        assert bad not in op.lower(), op
    assert canary not in op
    # Whatever op made in its home belongs to fwop.
    others = stack.exec("find", "/home/fwop", "-not", "-user", "fwop").stdout
    assert others == b"", others
