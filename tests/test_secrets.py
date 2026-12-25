import os
import secrets as stdlib_secrets
import sys
from pathlib import Path

import pytest

from frankenweb import secrets

READ = ["read", "--no-newline", "op://vault/item/field"]


@pytest.fixture(autouse=True)
def _connect_host(monkeypatch):
    """Connect is the only sign-in: every holder here gets an https host."""
    monkeypatch.setenv(secrets.CONNECT_HOST_ENV, "https://connect.test")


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
    with pytest.raises(ValueError, match="not a 1Password token"):
        secrets.clean_token(raw)


def test_clean_token_strips_bom_and_newline():
    assert secrets.clean_token(b"\xef\xbb\xbfops_abc\r\n") == b"ops_abc"


def test_op_env_never_holds_the_token(monkeypatch):
    monkeypatch.delenv(secrets.TOKEN_ENV, raising=False)
    h = secrets.TokenHolder()
    with pytest.raises(secrets.SessionLocked):
        h.op_env()
    h.set(b"ops_canary")
    env = h.op_env()
    assert secrets.TOKEN_ENV not in env
    assert "ops_canary" not in "".join(env.values())
    assert os.environ.get(secrets.TOKEN_ENV) is None  # never put into our own environment
    h.set(None)
    assert not h.loaded


def test_the_token_reaches_op_but_never_opreaps_environment(tmp_path, monkeypatch):
    """opreap gets the token on stdin: exec makes it dumpable until the interpreter
    runs, so a token in its environment would be readable by the core's uid."""
    import subprocess

    canary = f"ops_{stdlib_secrets.token_hex(16)}"
    seen = tmp_path / "seen"
    fake = tmp_path / "op"
    fake.write_text(
        f"#!{sys.executable}\nimport os\n"
        f"open({str(seen)!r}, 'w').write(os.environ.get('OP_CONNECT_TOKEN', '-'))\n"
        "print('ok')\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    spawned: list[dict] = []
    real = subprocess.Popen

    def popen(argv, **kw):
        spawned.append({"argv": list(argv), "env": dict(kw["env"]), "stdin": kw["stdin"]})
        return real(argv, **kw)

    monkeypatch.setattr(secrets.subprocess, "Popen", popen)
    h = secrets.TokenHolder()
    h.set(canary.encode())
    assert h.run_op(READ) == b"ok\n"
    assert seen.read_text() == canary  # op had it
    (call,) = spawned
    assert call["stdin"] == subprocess.PIPE
    assert canary not in " ".join(call["argv"])
    assert canary not in " ".join(call["env"].values())


def test_opreap_refuses_to_run_without_a_token_frame(tmp_path):
    import subprocess

    marker = tmp_path / "ran"
    done = subprocess.run(
        [*secrets.opreap_python(), "-m", "frankenweb.opreap", str(os.getpid()), "5"]
        + ["touch", str(marker)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    assert done.returncode == 125
    assert b"no token frame" in done.stderr
    assert not marker.exists()


def _user(name: str, uid: int, home: str = "/home/fwop"):
    import pwd

    return pwd.struct_passwd((name, "x", uid, uid, "", home, "/usr/sbin/nologin"))


def _as_root_with(monkeypatch, users: dict[str, int], op: str | None = "/usr/local/bin/op"):
    monkeypatch.setattr(secrets.os, "geteuid", lambda: 0)
    monkeypatch.setattr(secrets.shutil, "which", lambda _name: op)

    def getpwnam(name):
        if name not in users:
            raise KeyError(name)
        return _user(name, users[name])

    monkeypatch.setattr(secrets.pwd, "getpwnam", getpwnam)


def test_op_is_separated_only_as_root_with_its_own_user(monkeypatch):
    monkeypatch.delenv(secrets.OP_USER_ENV, raising=False)
    monkeypatch.setattr(secrets.shutil, "which", lambda _name: "/usr/local/bin/op")
    monkeypatch.setattr(secrets.os, "geteuid", lambda: 1000)
    assert "caller's uid" in (secrets.op_separation() or "")
    _as_root_with(monkeypatch, {"fwop": 10002})
    assert secrets.op_separation() is None
    _as_root_with(monkeypatch, {})
    assert "no user 'fwop'" in (secrets.op_separation() or "")
    _as_root_with(monkeypatch, {"fwop": 0})
    assert "is root" in (secrets.op_separation() or "")
    _as_root_with(monkeypatch, {"other": 10003})
    monkeypatch.setenv(secrets.OP_USER_ENV, "other")
    assert secrets.op_separation() is None


def test_a_missing_op_is_separated(monkeypatch):
    monkeypatch.setattr(secrets.shutil, "which", lambda _name: None)
    assert secrets.op_separation() is None
    assert secrets.browser_gate({}) is None


def test_browser_gate_refuses_a_same_uid_op_unless_accepted(monkeypatch):
    monkeypatch.setattr(secrets.shutil, "which", lambda _name: "/usr/bin/op")
    monkeypatch.setattr(secrets.os, "geteuid", lambda: 1000)
    assert "browsers stay off" in (secrets.browser_gate({}) or "")
    assert secrets.browser_gate({secrets.UNSAFE_SAME_UID_OP: "1"}) is None
    assert secrets.browser_gate({secrets.UNSAFE_SAME_UID_OP: "yes"}) is not None
    _as_root_with(monkeypatch, {"fwop": 10002})
    assert secrets.browser_gate({}) is None


def test_opreap_switches_op_to_its_user_as_root(monkeypatch):
    from frankenweb import opreap

    monkeypatch.delenv(secrets.OP_USER_ENV, raising=False)
    monkeypatch.setattr(opreap.os, "geteuid", lambda: 1000)
    assert opreap.op_user() is None  # not root: no switch possible
    monkeypatch.setattr(opreap.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        opreap.pwd,
        "getpwnam",
        lambda name: _user(name, {"fw": 10001, "fwop": 10002}[name], f"/home/{name}"),
    )
    user = opreap.op_user()
    assert user is not None and user.pw_uid == 10002
    host = {secrets.CONNECT_HOST_ENV: "https://connect.test"}
    env, switch = opreap.child_setup(
        user, {"HOME": "/root", "PATH": "/bin", **host}, bytearray(b"c_x")
    )
    assert switch == {"user": 10002, "group": 10002, "extra_groups": []}
    assert env["HOME"] == "/home/fwop" and env["TMPDIR"] == "/home/fwop/tmp"
    assert env["OP_CONNECT_TOKEN"] == "c_x" and env["PATH"] == "/bin"
    env, switch = opreap.child_setup(None, {"HOME": "/home/me", **host}, bytearray(b"c_x"))
    assert switch == {} and env["HOME"] == "/home/me"
    monkeypatch.setattr(opreap.pwd, "getpwnam", lambda name: _user(name, 0))
    with pytest.raises(KeyError):
        opreap.op_user()  # never root

    def missing(name):
        raise KeyError(name)

    monkeypatch.setattr(opreap.pwd, "getpwnam", missing)
    with pytest.raises(KeyError):
        opreap.op_user()


def test_op_env_passes_the_op_user_through(monkeypatch):
    h = secrets.TokenHolder()
    h.set(b"ops_x")
    monkeypatch.setenv(secrets.OP_USER_ENV, "someone")
    assert h.op_env()[secrets.OP_USER_ENV] == "someone"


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
    assert h.run_op(READ) == b"ok\n"
    lines = log.read_text().splitlines()
    assert [ln.split()[0] for ln in lines] == ["op", "daemon"]
    assert all(ln.endswith("yes") for ln in lines)  # both held the token
    assert not any(_alive(int(ln.split()[1])) for ln in lines)


def test_op_timeout_is_reported(tmp_path, monkeypatch):
    fake = tmp_path / "op"
    fake.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(secrets, "CONNECT_TIMEOUT_S", 1)
    h = secrets.TokenHolder()
    h.set(b"ops_canary")
    with pytest.raises(secrets.OpError, match="timed out"):
        h.run_op(READ)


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
        h.read("op://v/i/f")
    h.set(b"ops_x")
    with pytest.raises(secrets.OpError, match="not installed"):
        h.read("op://v/i/f")


CORE_SCRIPT = """
import os, sys
from frankenweb import secrets
h = secrets.TokenHolder()
h.set(sys.argv[1].encode())
print("ready", flush=True)
try:
    h.run_op(["read", "--no-newline", "op://v/i/f"])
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
        held = "yes" if os.environ.get("OP_CONNECT_TOKEN") == {canary!r} else "no"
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
    assert h.run_op(READ) == b"ok\n"
    assert seen.read_text().split() == ["false", "--cache=false", *READ]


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


OPREAP_USERS = """
import os, pwd, subprocess, sys
from frankenweb import opreap
opreap.os.geteuid = lambda: 0
def lookup(name):
    uid, gid = {"fwop": (10002, 10003), "fw": (10001, 10001)}[name]
    return pwd.struct_passwd((name, "x", uid, gid, "", f"/home/{name}", "/usr/sbin/nologin"))
opreap.pwd.getpwnam = lookup
"""
OPREAP_AS_ROOT = (
    OPREAP_USERS
    + """
real = subprocess.Popen
def popen(cmd, **kw):
    print("switch", kw.pop("user", None), kw.pop("group", None), kw.pop("extra_groups", None),
          kw["env"]["HOME"], flush=True)
    return real(cmd, **kw)
opreap.subprocess.Popen = popen
sys.exit(opreap.main([str(os.getppid()), "10", "true"]))
"""
)


def test_opreap_as_root_starts_op_with_the_op_users_ids(tmp_path):
    """Run opreap's main (in a child, pretending to be root): the Popen of op carries
    the op user's uid, gid and no supplementary groups."""
    import subprocess

    proc = subprocess.Popen(
        [*secrets.opreap_python(), "-c", OPREAP_AS_ROOT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out, err = proc.communicate(secrets.frame(b"ops_x"), timeout=30)
    assert proc.returncode == 0, err
    assert out.split() == [b"switch", b"10002", b"10003", b"[]", b"/home/fwop"]


OPREAP_NO_SETUID = (
    OPREAP_USERS
    + """
def popen(cmd, **kw):
    raise PermissionError(1, "Operation not permitted")
opreap.subprocess.Popen = popen
sys.exit(opreap.main([str(os.getppid()), "10", "true"]))
"""
)


def test_opreap_fails_when_it_cannot_switch_to_the_op_user():
    """Root without CAP_SETUID: the Popen of op fails. opreap exits 126, never 0, so
    the core cannot read an empty answer as success (review G4)."""
    import subprocess

    proc = subprocess.Popen(
        [*secrets.opreap_python(), "-c", OPREAP_NO_SETUID],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out, err = proc.communicate(secrets.frame(b"ops_x"), timeout=30)
    assert proc.returncode == 126, err
    assert b"opreap: cannot start true as fwop: [Errno 1] Operation not permitted" in err
    assert out == b""


def _users_as_root(monkeypatch, table: dict[str, tuple[int, int, str]]):
    """Root with op installed; table: name -> (uid, gid, home)."""
    import pwd

    monkeypatch.setattr(secrets.os, "geteuid", lambda: 0)
    monkeypatch.setattr(secrets.os, "getuid", lambda: 0)
    monkeypatch.setattr(secrets.shutil, "which", lambda _name: "/usr/local/bin/op")

    def getpwnam(name):
        uid, gid, home = table[name]  # KeyError when missing, as pwd does
        return pwd.struct_passwd((name, "x", uid, gid, "", home, "/usr/sbin/nologin"))

    monkeypatch.setattr(secrets.pwd, "getpwnam", getpwnam)


@pytest.mark.parametrize(
    ("op_user", "why"),
    [
        (("fw", 10001, 10001, "/home/fw"), "shares its uid"),  # FW_OP_USER=fw (review F3)
        (("x", 10001, 10005, "/home/x"), "shares its uid, group or home"),  # fw's uid
        (("x", 10005, 10001, "/home/x"), "shares its uid, group or home"),  # fw's group
        (("x", 10005, 10005, "/home/fw"), "shares its uid, group or home"),  # fw's home
        (("x", 10005, 10005, "/home/fw/"), "shares its uid, group or home"),  # spelled apart
        (("x", 0, 10005, "/root"), "is root"),
        (("x", 10005, 0, "/root"), "is root"),
    ],
)
def test_op_never_runs_as_a_user_the_browsers_share(monkeypatch, op_user, why):
    from frankenweb import opreap

    name, uid, gid, home = op_user
    _users_as_root(monkeypatch, {"fw": (10001, 10001, "/home/fw"), name: (uid, gid, home)})
    monkeypatch.setenv(secrets.OP_USER_ENV, name)
    assert why in (secrets.op_separation() or "")
    assert "browsers stay off" in (secrets.browser_gate({}) or "")
    monkeypatch.setattr(opreap.os, "geteuid", lambda: 0)
    with pytest.raises(KeyError, match=why):
        opreap.op_user()  # opreap refuses it as well: op never runs


def test_op_never_runs_as_our_own_uid(monkeypatch):
    _users_as_root(monkeypatch, {"fw": (10001, 10001, "/home/fw"), "me": (10007, 10007, "/m")})
    monkeypatch.setattr(secrets.os, "getuid", lambda: 10007)
    monkeypatch.setenv(secrets.OP_USER_ENV, "me")
    assert "our own uid" in (secrets.op_separation() or "")


def test_a_separate_op_user_passes(monkeypatch):
    _users_as_root(
        monkeypatch, {"fw": (10001, 10001, "/home/fw"), "fwop": (10002, 10002, "/home/fwop")}
    )
    monkeypatch.delenv(secrets.OP_USER_ENV, raising=False)
    assert secrets.op_separation() is None
    assert secrets.browser_gate({}) is None


# --- S2 merge condition: engine processes run unprivileged (review F2) ----------------

STATUS = (
    "Name:\tx\nUid:\t{uid}\nCapInh:\t{inh}\nCapPrm:\t{prm}\n"
    "CapEff:\t{eff}\nCapBnd:\t{bnd}\nCapAmb:\t{amb}\nNoNewPrivs:\t{nnp}\n"
)
PTRACE, DAC_READ, DAC_OVERRIDE, SYS_ADMIN = "80000", "4", "2", "200000"


def _status(uid=10001, inh="0", prm="0", eff="0", bnd="0", amb="0", nnp="1") -> str:
    """uid: one uid for all four columns, or a tuple (real, effective, saved, fs)."""
    uids = "\t".join(map(str, uid if isinstance(uid, tuple) else (uid,) * 4))
    return STATUS.format(uid=uids, inh=inh, prm=prm, eff=eff, bnd=bnd, amb=amb, nnp=nnp)


@pytest.fixture
def op_is_fwop(monkeypatch):
    """The op user is fwop, uid 10002, whatever this host's passwd says."""
    import pwd

    def getpwnam(name):
        if name != "fwop":
            raise KeyError(name)
        return pwd.struct_passwd((name, "x", 10002, 10002, "", "/home/fwop", "/usr/sbin/nologin"))

    monkeypatch.setattr(secrets.pwd, "getpwnam", getpwnam)
    monkeypatch.delenv(secrets.OP_USER_ENV, raising=False)


@pytest.mark.parametrize(
    ("euid", "fields", "why"),
    [
        (0, {}, "runs as root"),
        (10001, {"eff": "80"}, "CAP_SETUID (CapEff)"),
        (10001, {"prm": "80"}, "CAP_SETUID (CapPrm)"),
        (10001, {"bnd": "40"}, "CAP_SETGID (CapBnd)"),
        (10001, {"bnd": "a80425fb"}, "CAP_SETGID, CAP_SETUID"),  # docker default set
        (10001, {"nnp": "0"}, "no_new_privs is off"),
        (10001, {}, None),
        # Review H1: any capability in any set, not only CAP_SETUID and CAP_SETGID.
        (10001, {"eff": PTRACE}, "CAP_SYS_PTRACE (CapEff)"),
        (10001, {"prm": DAC_READ}, "CAP_DAC_READ_SEARCH (CapPrm)"),
        (10001, {"inh": DAC_OVERRIDE}, "CAP_DAC_OVERRIDE (CapInh)"),
        (10001, {"amb": PTRACE}, "CAP_SYS_PTRACE (CapAmb)"),
        (10001, {"bnd": SYS_ADMIN}, "CAP_SYS_ADMIN (CapBnd)"),
        # CAP_BLOCK_SUSPEND (bit 36): not in CAP_NAMES, so it shows as raw bits.
        (10001, {"eff": "1000000000"}, "bits 0x1000000000 (CapEff)"),
        # Review H2: the op user's uid, as euid or as any of the other uids.
        (10002, {}, "runs as the op user"),
        (10001, {"uid": 10002}, "may become the op user"),
        (10001, {"uid": 0}, "may become root again"),
        (10001, {"uid": (10002, 10001, 10001, 10001)}, "may become the op user"),  # real
        (10001, {"uid": (10001, 10001, 0, 10001)}, "may become root again"),  # saved
        (10001, {"uid": (10001, 10001, 10001, 10002)}, "may become the op user"),  # fs
    ],
)
def test_privilege_problem(op_is_fwop, euid, fields, why):
    got = secrets.privilege_problem(_status(**fields), euid=euid)
    assert (got is None) if why is None else (why in (got or "")), got


@pytest.mark.parametrize("key", [*secrets.CAP_SETS, "Uid"])
def test_privilege_problem_refuses_a_status_without_a_capability_line(op_is_fwop, key):
    status = "".join(line + "\n" for line in _status().splitlines() if not line.startswith(key))
    assert secrets.privilege_problem(status, euid=10001) == f"has no {key} line in its status"


@pytest.mark.parametrize(
    ("line", "replacement", "why"),
    [
        # Review L1: a short, empty or non-numeric line is as untrusted as a missing one.
        ("Uid", "Uid:\t\n", "has a malformed Uid line"),
        ("Uid", "Uid:\t10001\n", "has a malformed Uid line"),
        ("Uid", "Uid:\t10001\t10001\t10001\n", "has a malformed Uid line"),
        ("Uid", "Uid:\t10001\t10001\t10001\t10001\t10001\n", "has a malformed Uid line"),
        ("Uid", "Uid:\t10001\t10001\tx\t10001\n", "has a malformed Uid line"),
        ("Uid", "Uid:\t10001\t10001\t-1\t10001\n", "has a malformed Uid line"),
        ("CapEff", "CapEff:\t\n", "has a malformed CapEff line"),
        ("CapBnd", "CapBnd:\t \n", "has a malformed CapBnd line"),
        ("CapAmb", "CapAmb:\tzz\n", "has a malformed CapAmb line"),
        ("CapPrm", "CapPrm:\t0x0\n", "has a malformed CapPrm line"),
        ("CapInh", "CapInh:\t-0\n", "has a malformed CapInh line"),
        # Review L2: no_new_privs must be exactly 1; missing or any other value is off.
        ("NoNewPrivs", "", "no_new_privs is off"),
        ("NoNewPrivs", "NoNewPrivs:\t2\n", "no_new_privs is off"),
        ("NoNewPrivs", "NoNewPrivs:\t\n", "no_new_privs is off"),
    ],
)
def test_privilege_problem_refuses_a_malformed_status(op_is_fwop, line, replacement, why):
    lines = _status().splitlines(keepends=True)
    status = "".join(replacement if ln.startswith(f"{line}:") else ln for ln in lines)
    assert status != _status()
    got = secrets.privilege_problem(status, euid=10001)
    assert why in (got or ""), got


def test_privilege_problem_names_the_configured_op_user(monkeypatch):
    """FW_OP_USER names another op user: its uid counts, and fwop is not looked up."""
    import pwd

    def getpwnam(name):
        if name != "other":
            raise KeyError(name)
        return pwd.struct_passwd((name, "x", 10009, 10009, "", "/h", "/bin/false"))

    monkeypatch.setattr(secrets.pwd, "getpwnam", getpwnam)
    monkeypatch.setenv(secrets.OP_USER_ENV, "other")
    assert secrets.privilege_problem(_status(), euid=10009) == "runs as the op user"


def test_privilege_problem_without_an_op_user(monkeypatch):
    def missing(name):
        raise KeyError(name)

    monkeypatch.setattr(secrets.pwd, "getpwnam", missing)
    assert secrets.privilege_problem(_status(uid=10002), euid=10002) is None


@pytest.mark.parametrize(("nnp", "why"), [("1", None), ("0", "no_new_privs is off")])
def test_privilege_problem_reads_proc_self_status(op_is_fwop, monkeypatch, nnp, why):
    """No status given: it reads /proc/self/status (faked here, so the host's own
    capabilities do not decide the result)."""
    read: list[str] = []

    class FakePath:
        def __init__(self, path: str) -> None:
            read.append(path)

        def read_text(self) -> str:
            return _status(nnp=nnp)

    monkeypatch.setattr(secrets, "Path", FakePath)
    got = secrets.privilege_problem(euid=10001)
    assert read == ["/proc/self/status"]
    assert (got is None) if why is None else (why in (got or "")), got


def test_assert_unprivileged_exits(monkeypatch, capsys):
    monkeypatch.setattr(secrets, "privilege_problem", lambda: "runs as root")
    with pytest.raises(SystemExit) as exc:
        secrets.assert_unprivileged("worker x")
    assert exc.value.code == 126
    assert "worker x: refusing to run engine code" in capsys.readouterr().err
    monkeypatch.setattr(secrets, "privilege_problem", lambda: None)
    secrets.assert_unprivileged("worker x")


@pytest.mark.parametrize("name", ["fwop", "alias", "custom", "other"])
def test_engine_drop_refuses_op_and_uid_aliases(monkeypatch, name):
    _users_as_root(
        monkeypatch,
        {
            "fwop": (10002, 10002, "/home/fwop"),
            "alias": (10002, 10006, "/home/alias"),
            "custom": (10007, 10007, "/home/custom"),
            "other": (10007, 10008, "/home/other"),
        },
    )
    monkeypatch.setenv(secrets.OP_USER_ENV, "custom")
    with pytest.raises(OSError, match="op user"):
        secrets.engine_drop_argv(name)


@pytest.mark.parametrize("name", ["10002", "+10002", "010002", " 10002"])
def test_engine_drop_refuses_numeric_spellings(name):
    with pytest.raises(ValueError, match="account name"):
        secrets.engine_drop_argv(name)


def test_engine_drop_recipe_without_image_accounts(monkeypatch):
    _users_as_root(monkeypatch, {})
    assert secrets.engine_drop_argv()[1:3] == ["--reuid=fw", "--regid=fw"]
    for name in ("fwop", "custom"):
        monkeypatch.setenv(secrets.OP_USER_ENV, name)
        with pytest.raises(OSError, match="op user"):
            secrets.engine_drop_argv(name)


@pytest.mark.parametrize("ids", [(10003, 17, "/x"), (17, 10003, "/x"), (17, 17, "/w/")])
def test_op_is_separate_from_workers_even_without_fw(monkeypatch, ids):
    from frankenweb import opreap

    _users_as_root(monkeypatch, {"fwworker": (10003, 10003, "/w"), "custom": ids})
    monkeypatch.setenv(secrets.OP_USER_ENV, "custom")
    assert "worker user" in (secrets.op_separation() or "")
    with pytest.raises(KeyError, match="worker user"):
        opreap.op_user()
    with pytest.raises(OSError, match="op user"):
        secrets.engine_drop_argv(secrets.worker_user())


def test_engine_drop_argv_is_the_full_recipe():
    assert secrets.engine_drop_argv("u") == [
        "setpriv",
        "--reuid=u",
        "--regid=u",
        "--clear-groups",
        "--inh-caps=-all",
        "--bounding-set=-all",
        "--no-new-privs",
        "--",
    ]


def test_browser_node_drops_like_engine_drop_argv():
    """deploy/browser-node and engine_drop_argv() are one recipe, for secrets.BROWSER_USER."""
    from pathlib import Path

    node = (Path(__file__).parent.parent / "deploy" / "browser-node").read_text()
    tokens = node[node.index("setpriv") :].replace("\\\n", " ").split()
    # Token lists, not joined strings: a flag dropped from the end of one side must
    # not pass as a string prefix of the other (review G1).
    assert tokens[: tokens.index("--") + 1] == secrets.engine_drop_argv()
    assert f"HOME=/home/{secrets.BROWSER_USER} " in node
    assert "exec /usr/bin/env -i " in node
    assert 'PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:?}"' in node
    assert "FETCH_VPN_PROXY" not in node and "SITE_SESSIONS" not in node


# --- 1Password Connect ------------------------------------------------------

FAKE_CONNECT_OP = """#!{python}
import json, os, sys, time
env = os.environ
with open({log!r}, "a") as f:
    f.write(json.dumps({{
        "args": sys.argv[1:],
        "service": env.get("OP_SERVICE_ACCOUNT_TOKEN"),
        "host": env.get("OP_CONNECT_HOST"),
        "connect": env.get("OP_CONNECT_TOKEN"),
    }}) + "\\n")
if os.path.exists({stall!r}):
    time.sleep(30)
sys.stdout.write("via-connect" if env.get("OP_CONNECT_HOST") else "via-service")
"""


def _connect_op(tmp_path, monkeypatch) -> Path:
    log = tmp_path / "calls.log"
    fake = tmp_path / "op"
    fake.write_text(
        FAKE_CONNECT_OP.format(python=sys.executable, log=str(log), stall=str(tmp_path / "stall"))
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    return log


def _calls(log: Path) -> list[dict]:
    import json

    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _holder(
    host: str = "https://connect.example", token: bytes = b"connect_canary"
) -> secrets.TokenHolder:
    h = secrets.TokenHolder({secrets.CONNECT_HOST_ENV: host})
    h.set(token)
    return h


def test_reads_go_through_connect(tmp_path, monkeypatch):
    log = _connect_op(tmp_path, monkeypatch)
    monkeypatch.setenv(secrets.TOKEN_ENV, "ops_leak")  # never passed on to op
    h = _holder()
    assert h.connect == "ready"
    assert h.read("op://web-sessions/item/field") == b"via-connect"
    assert h.run_op(["item", "get", "x", "--vault", "v", "--format", "json"]) == b"via-connect"
    assert h.run_op(["item", "get", "x", "--format=json"]) == b"via-connect"
    calls = _calls(log)
    assert len(calls) == 3
    for call in calls:
        assert call["host"] == "https://connect.example"
        assert call["connect"] == "connect_canary"
        assert call["service"] is None


def test_op_runs_only_what_connect_serves(tmp_path, monkeypatch):
    """No service account: whoami, item list, writes and plain item get never run."""
    log = _connect_op(tmp_path, monkeypatch)
    h = _holder()
    for args in (
        ["whoami", "--format", "json"],
        ["item", "list", "--vault", "v", "--format", "json"],
        ["item", "edit", "x", "--vault", "v"],
        ["item", "create", "--vault", "v"],
        ["item", "get", "x", "--vault", "v"],
    ):
        with pytest.raises(secrets.OpError, match="not available through Connect"):
            h.run_op(args)
    assert _calls(log) == []


def test_opreap_gives_op_the_connect_token_only():
    from frankenweb import opreap

    env = {secrets.CONNECT_HOST_ENV: "https://x", secrets.TOKEN_ENV: "leak", "PATH": "/bin"}
    out, _ = opreap.child_setup(None, dict(env), bytearray(b"c_x"))
    assert out == {"PATH": "/bin", "OP_CONNECT_HOST": "https://x", "OP_CONNECT_TOKEN": "c_x"}
    for bad in ({secrets.CONNECT_HOST_ENV: "http://x"}, {}, {"OP_CONNECT_HOST": "https://x"}):
        with pytest.raises(ValueError, match="https"):
            opreap.child_setup(None, dict(bad), bytearray(b"c_x"))


def test_desktop_session_saves_never_use_connect(monkeypatch):
    """Writes run on the desktop with its own sign-in: Connect is read-only and may lag."""
    import subprocess

    from frankenweb import capture

    seen: list[dict] = []

    def run(argv, **kw):
        seen.append(kw["env"])
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    monkeypatch.setattr(capture.subprocess, "run", run)
    for name in (*secrets.CONNECT_VARS, secrets.TOKEN_ENV):
        monkeypatch.setenv(name, "leak")
    capture.op("item", "edit", "x", "--vault", "v", data={})
    assert not any(name in seen[0] for name in (*secrets.CONNECT_VARS, secrets.TOKEN_ENV))


def test_a_stalled_connect_fails_fast_with_no_fallback(tmp_path, monkeypatch):
    log = _connect_op(tmp_path, monkeypatch)
    (tmp_path / "stall").touch()
    monkeypatch.setattr(secrets, "CONNECT_TIMEOUT_S", 1)
    h = _holder()
    with pytest.raises(secrets.OpError, match="timed out"):
        h.read("op://web-sessions/item/field")
    assert len(_calls(log)) == 1  # one try, no second account


def test_a_failed_connect_read_fails_with_no_fallback(tmp_path, monkeypatch):
    log = _connect_op(tmp_path, monkeypatch)
    fake = tmp_path / "op"
    fake.write_text(fake.read_text().replace("sys.stdout.write(", "sys.exit(1) or print("))
    h = _holder()
    with pytest.raises(secrets.OpError, match="op read failed"):
        h.read("op://web-sessions/item/field")
    assert len(_calls(log)) == 1


@pytest.mark.parametrize(
    "host",
    [
        "http://connect.example",
        "connect.example",
        "https://user@connect.example",
        "https://connect.example/path",
        "https://connect.example/?x=1",
        "https://",
        "https://connect.example:99999",
        "ftp://connect.example",
    ],
)
def test_connect_only_over_https(host, tmp_path, monkeypatch):
    log = _connect_op(tmp_path, monkeypatch)
    h = _holder(host)
    assert h.connect_host is None and h.connect == "off"
    with pytest.raises(secrets.OpError, match="Connect is off"):
        h.read("op://web-sessions/item/field")
    with pytest.raises(secrets.OpError, match="Connect is off"):
        h.list_items("web-sessions")
    assert _calls(log) == []


def test_connect_host_settings():
    env = {secrets.CONNECT_HOST_ENV: " https://c.example:8443/ "}
    assert secrets.connect_host(env) == "https://c.example:8443"
    assert secrets.connect_host({}) is None


def test_an_older_launcher_frame_keeps_the_connect_line(tmp_path, monkeypatch):
    log = _connect_op(tmp_path, monkeypatch)
    h = _holder(token=b"ops_service\nconnect_canary")
    assert h.read("op://web-sessions/item/field") == b"via-connect"
    (call,) = _calls(log)
    assert call["connect"] == "connect_canary" and call["service"] is None


def test_lock_drops_the_connect_token(tmp_path, monkeypatch):
    log = _connect_op(tmp_path, monkeypatch)
    h = _holder()
    h.set(None)
    assert h.connect == "missing" and not h.loaded
    with pytest.raises(secrets.SessionLocked):
        h.read("op://web-sessions/item/field")
    with pytest.raises(secrets.SessionLocked):
        h.list_items("web-sessions")
    h.set(b"connect_other")
    assert h.read("op://web-sessions/item/field") == b"via-connect"
    assert _calls(log)[0]["connect"] == "connect_other"


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (b"conn_a\n", b"conn_a"),
        (b"ops_a\r\nconn_b\r\n", b"conn_b"),  # the older two-line form
        (b"\xef\xbb\xbfops_a\nconn_b", b"conn_b"),
    ],
)
def test_clean_tokens(raw, want):
    assert secrets.clean_tokens(raw) == want


@pytest.mark.parametrize("raw", [b"ops_a\nconn b", b"ops_a\nb\nc", b"ops_a\n\nconn_b"])
def test_clean_tokens_rejects(raw):
    with pytest.raises(ValueError):
        secrets.clean_tokens(raw)


@pytest.mark.parametrize("raw", [b"ops_service", b"x\nops_service"])
def test_a_service_account_token_alone_is_refused(raw):
    with pytest.raises(ValueError, match="service account token"):
        secrets.clean_tokens(raw)


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ({"sessions": "locked", "connect": "missing"}, 3),
        ({"sessions": "unlocked", "connect": "loaded"}, 0),
        ({"sessions": "unlocked", "connect": "off"}, 4),
        ({"sessions": "unlocked"}, 0),  # an older launcher
    ],
)
def test_quiet_status_tells_the_loader_connect_is_off(monkeypatch, reply, code):
    from types import SimpleNamespace
    from typing import Any, cast

    from frankenweb import cli

    monkeypatch.setattr(cli.control, "call", lambda *_a, **_k: reply)
    args = SimpleNamespace(check=False, quiet=True)
    paths = cast(Any, SimpleNamespace(control_sock=None))
    assert cli.cmd_secrets_status(paths, args) == code


# --- the Connect REST API (inventory and status check) ----------------------

VAULTS = [{"id": "vault1", "name": "web-sessions"}, {"id": "vault2", "name": "automated"}]
ITEMS = [
    {"id": "item1", "title": "AliExpress session", "vault": {"id": "vault1"}, "category": "X"},
    {"id": "item2", "title": "eBay API (frankenweb)", "vault": {"id": "vault1"}},
]


def _rest(h: secrets.TokenHolder, handler) -> list:
    """Serve Connect from `handler(request) -> httpx.Response`; returns the requests."""
    import httpx

    seen: list = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    h.connect_transport = httpx.MockTransport(handle)
    return seen


def _connect_api(request):
    import httpx

    if request.url.path == "/v1/vaults":
        return httpx.Response(200, json=VAULTS)
    if request.url.path == "/v1/vaults/vault1/items":
        return httpx.Response(200, json=ITEMS)
    return httpx.Response(400, json={"message": "secret body never shown"})


def test_inventory_lists_through_the_connect_rest_api(tmp_path, monkeypatch):
    log = _connect_op(tmp_path, monkeypatch)
    h = _holder()
    seen = _rest(h, _connect_api)
    items = h.list_items("web-sessions")
    assert items == [
        {"id": "item1", "title": "AliExpress session", "vault": {"id": "vault1"}},
        {"id": "item2", "title": "eBay API (frankenweb)", "vault": {"id": "vault1"}},
    ]
    assert [str(r.url) for r in seen] == [
        "https://connect.example/v1/vaults",
        "https://connect.example/v1/vaults/vault1/items",
    ]
    assert all(r.headers["authorization"] == "Bearer connect_canary" for r in seen)
    assert h.list_items("vault1") == items  # a vault ID works too
    assert h.item_id("web-sessions", "eBay API (frankenweb)") == ("vault1", "item2")
    assert h.item_id("web-sessions", "missing") is None
    assert h.whoami() == {
        "connect": "https://connect.example",
        "vaults": ["automated", "web-sessions"],
    }
    assert _calls(log) == []  # no op process, no service account


@pytest.mark.parametrize(
    ("handler", "why"),
    [
        (
            lambda r: __import__("httpx").Response(401, text="bad token canary"),
            "HTTP 401 for vaults",
        ),
        (lambda r: __import__("httpx").Response(200, json={"not": "a list"}), "not a list"),
        (lambda r: __import__("httpx").Response(200, text="<html>"), "not JSON"),
        (
            lambda r: __import__("httpx").Response(302, headers={"location": "https://evil.test/"}),
            "HTTP 302",
        ),
    ],
)
def test_connect_rest_errors_name_the_status_only(handler, why):
    h = _holder()
    seen = _rest(h, handler)
    with pytest.raises(secrets.OpError, match=why) as err:
        h.list_items("web-sessions")
    assert "canary" not in str(err.value)
    assert len(seen) == 1  # no redirect followed, no retry


def test_connect_without_the_vault_fails():
    import httpx

    h = _holder()
    _rest(h, lambda r: httpx.Response(200, json=[{"id": "v9", "name": "other"}]))
    with pytest.raises(secrets.OpError, match="no vault 'web-sessions'"):
        h.list_items("web-sessions")


@pytest.mark.parametrize(
    ("exc", "why"),
    [
        ("ConnectTimeout", "Connect timed out"),
        ("ReadTimeout", "Connect timed out"),
        ("ConnectError", "Connect request failed \\(ConnectError\\)"),
    ],
)
def test_connect_down_fails_fast(exc, why):
    import httpx

    h = _holder()

    def down(request):
        raise getattr(httpx, exc)("down", request=request)

    seen = _rest(h, down)
    with pytest.raises(secrets.OpError, match=why):
        h.list_items("web-sessions")
    assert len(seen) == 1


def test_connect_client_ignores_proxy_settings(monkeypatch):
    """The token goes to the Connect host only, never to a proxy from the environment."""
    import httpx

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    made: list[dict] = []
    real = httpx.Client

    def client(**kw):
        made.append(kw)
        return real(**kw)

    monkeypatch.setattr(httpx, "Client", client)
    h = _holder()
    _rest(h, _connect_api)
    h.list_items("web-sessions")
    (kw,) = made
    assert kw["trust_env"] is False and kw["follow_redirects"] is False
    assert kw["timeout"] == secrets.CONNECT_TIMEOUT_S
