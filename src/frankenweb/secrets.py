"""The 1Password Service Account token, held in memory only.

Path of the token: a loader on the host pipes it into `fw secrets load`
(stdin), which hands it to the launcher over the control socket. The launcher
keeps it in process memory and writes it to the core child over a pipe (the
FW_TOKEN_FD descriptor). For each `op` call the core writes it to the opreap
wrapper's stdin; opreap puts it only into op's environment. opreap and op are
both gone when the call ends (opreap also kills the daemon op forks). It is
never in argv, a file, the compose config, a log, the cache or the environment
of any process but op.

The launcher, the core and opreap are non-dumpable with RLIMIT_CORE 0 (see
hardening), so a process of the same uid cannot read their memory. op is the
one process with the token in its environment. In the container the core runs
as root without CAP_SYS_PTRACE and opreap runs op as its own user (fwop): the
browsers the core launches run as fw, workers and their children as fwworker.
Neither has capabilities or can read another uid's
/proc/<pid>/environ. `op_separation()` says whether that holds; browsers refuse
to launch where it does not (a plain `uv run` on a desktop, where op runs under
the caller's uid, or an op user that shares a browser or worker uid, group or
home). Swap is the one way left to disk: the stack assumes a host without swap
for the container, or encrypted swap.

What the uid split does not cover: a root process keeps CAP_SETUID, so it can
become fwop and read op's environment (and op is dumpable to fwop after exec).
The guarantee is therefore "no other uid, and no root process but the launcher,
the core and opreap". At this head nothing else runs as root: in-process engines
run inside the core (which holds the token anyway), and the core starts no
engine as a process of its own.

Merge condition for S2 (worker, server and service engines): no process that
runs engine code may run as root. Every engine process runs as an unprivileged
uid (fw, or one of its own) with no capabilities, no supplementary groups and
no_new_privs, started through `engine_drop_argv()` the way deploy/browser-node
starts the browsers, and refuses to run otherwise: `assert_unprivileged()` is
the first thing an engine process calls. The core itself joins this rule once op
calls move to a process that keeps CAP_SETUID for that one job (the launcher):
until then the core runs as root and loads only in-process engines.

Pipe frames: 4-byte big-endian length, then the token. Length 0 clears it.

1Password Connect (optional): the loader may send a Connect token as a second
line after the service token. It takes the same path (launcher, pipe) as one
frame of "service\nconnect"; opreap gets one token per call on its stdin. With
FW_OP_CONNECT_HOST (an https URL) set as well, reads (`op read`, `op item get
--format json`) go to Connect and spend none of the service account's daily
requests. A Connect call has a short time limit; when it fails, the same call
runs once through the service account. Everything else (whoami, item list)
uses the service account only, and opreap gives op the variables of exactly one
sign-in method per call.
"""

import json
import logging
import os
import pwd
import re
import shutil
import string
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

TOKEN_ENV = "OP_SERVICE_ACCOUNT_TOKEN"  # noqa: S105 - the variable name, not a secret
OP_TIMEOUT_S = 30
MAX_TOKEN = 16384
CONNECT_HOST_ENV = "FW_OP_CONNECT_HOST"  # https URL of a 1Password Connect server
CONNECT_VARS = ("OP_CONNECT_HOST", "OP_CONNECT_TOKEN")  # what op reads; opreap sets them
CONNECT_TIMEOUT_S = 10  # a server can answer its heartbeat and stall on an item
CONNECT_RETRY_S = 60  # after a failed Connect call: service account only until then
LOG = logging.getLogger(__name__)


class SessionLocked(RuntimeError):
    """No token loaded: logged-in routes fall back to logged-out fetches."""


class OpError(RuntimeError):
    pass


def frame(token: bytes) -> bytes:
    return struct.pack(">I", len(token)) + token


def read_frame(fd: int) -> bytes | None:
    """One frame from a pipe; None at end of file."""
    head = _read_exact(fd, 4)
    if head is None:
        return None
    (size,) = struct.unpack(">I", head)
    if size > MAX_TOKEN:
        raise ValueError("token frame too large")
    if size == 0:
        return b""
    return _read_exact(fd, size)


def _read_exact(fd: int, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = os.read(fd, n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def redact(text: str, token: str, piece: int = 8) -> str:
    """Drop the token, and any run of `piece` or more of its characters, from a message."""
    if not token:
        return text
    text = text.replace(token, "<token>")
    for i in range(len(token) - piece + 1):
        window = token[i : i + piece]
        if window in text:
            text = text.replace(window, "<token>")
    return text


def connect_host(environ: dict[str, str] | os._Environ) -> str | None:
    """The 1Password Connect URL from the settings, or None when Connect is off.

    The Connect token goes only to an https host taken from these settings:
    anything else (plain http, a user name, a path) turns Connect off."""
    host = environ.get(CONNECT_HOST_ENV, "").strip()
    if not host:
        return None
    try:
        url = urlsplit(host)
        port = url.port
    except ValueError:
        url, port = None, None
    if (
        url is None
        or url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        LOG.warning("1Password Connect off: %s must be an https URL with no path", CONNECT_HOST_ENV)
        return None
    return f"https://{url.hostname}" + (f":{port}" if port else "")


def clean_tokens(raw: bytes) -> bytes:
    """What `fw secrets load` got: the service token, then optionally a Connect
    token on a second line. Both cleaned; joined by one newline."""
    lines = raw.strip().split(b"\n")
    if len(lines) > 2:
        raise ValueError("expected the service token, then at most a Connect token")
    return b"\n".join(clean_token(line) for line in lines)


def connect_call(args: list[str]) -> bool:
    """The op commands Connect serves: read, and item get with JSON output."""
    if args[:1] == ["read"]:
        return True
    return args[:2] == ["item", "get"] and (
        "--format=json" in args
        or any(a == "--format" and b == "json" for a, b in zip(args, args[1:], strict=False))
    )


def clean_token(raw: bytes) -> bytes:
    token = raw.strip().strip(b"\xef\xbb\xbf").strip()
    if not token or len(token) > MAX_TOKEN or any(c < 0x21 or c > 0x7E for c in token):
        raise ValueError("that is not a service account token (empty, too long or not ASCII)")
    return token


UNSAFE_SAME_UID_OP = "FW_UNSAFE_SAME_UID_OP"
OP_USER_ENV = "FW_OP_USER"  # also read by opreap
DEFAULT_OP_USER = "fwop"
BROWSER_USER = "fw"  # deploy/browser-node drops the drivers and browsers to this user
WORKER_USER = "fwworker"
CAP_SETUID = 7
CAP_SETGID = 6


def op_binary() -> Path | None:
    found = shutil.which("op")
    return Path(found) if found else None


def op_separation() -> str | None:
    """None when op runs under a uid of its own, else why not.

    Only root can switch op to its user (FW_OP_USER, default fwop); opreap refuses
    to run op as root when that user is missing. A missing op is separated: no call
    can put the token in anyone's environment."""
    if op_binary() is None:
        return None
    if os.geteuid() != 0:
        return "op runs under the caller's uid (only root can run it as its own user)"
    name = os.environ.get(OP_USER_ENV) or DEFAULT_OP_USER
    user = account(name)
    if user is None:
        return f"there is no user {name!r} to run op as"
    return op_user_problem(user)


def account(name: str) -> pwd.struct_passwd | None:
    """Image accounts need not exist on a development host."""
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def _overlap(user: pwd.struct_passwd, other: pwd.struct_passwd) -> bool:
    return (
        user.pw_uid == other.pw_uid
        or user.pw_gid == other.pw_gid
        or os.path.realpath(user.pw_dir) == os.path.realpath(other.pw_dir)
    )


def op_user_problem(user: pwd.struct_passwd) -> str | None:
    """Keep op's environment, config and temporary files private to its account."""
    name = user.pw_name
    if user.pw_uid == 0 or user.pw_gid == 0:
        return f"user {name!r} is root"
    if user.pw_uid in (os.getuid(), os.geteuid()):
        return f"user {name!r} is our own uid"
    for role, target in (("browser", BROWSER_USER), ("worker", WORKER_USER)):
        other = account(target)
        if other and _overlap(user, other):
            return f"user {name!r} shares its uid, group or home with the {role} user {target!r}"
    return None


def worker_user() -> pwd.struct_passwd:
    """A dropped worker needs its own account even if the unsafe host opt-in is set."""
    user = account(WORKER_USER)
    if user is None:
        raise OSError(f"no worker user {WORKER_USER!r}")
    if not user.pw_uid or not user.pw_gid:
        raise OSError("worker user has root uid or group")
    browser = account(BROWSER_USER)
    if browser and _overlap(user, browser):
        raise OSError("worker user shares its uid, group or home with the browser user")
    return user


def engine_drop_argv(user: str | pwd.struct_passwd = BROWSER_USER) -> list[str]:
    """Drop to a named account or the exact ids used for worker state ownership.

    The browser recipe can be built outside the image. Reject numeric spellings
    that setpriv could interpret as ids instead of looking up an account name.
    Check the configured op identity here, before filtering FW_* out of the child.
    """
    if isinstance(user, str):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", user):
            raise ValueError("engine drop requires an account name")
        name = uid = gid = user
        target = account(name)
    else:
        name, uid, gid = user.pw_name, str(user.pw_uid), str(user.pw_gid)
        target = user
    for op_name in {DEFAULT_OP_USER, os.environ.get(OP_USER_ENV) or DEFAULT_OP_USER}:
        op = account(op_name)
        if name == op_name or (target and op and _overlap(target, op)):
            raise OSError("refusing engine drop: account overlaps the op user")
    return [
        "setpriv",
        f"--reuid={uid}",
        f"--regid={gid}",
        "--clear-groups",
        "--inh-caps=-all",
        "--bounding-set=-all",
        "--no-new-privs",
        "--",
    ]


CAP_NAMES = {
    CAP_SETUID: "CAP_SETUID",
    CAP_SETGID: "CAP_SETGID",
    1: "CAP_DAC_OVERRIDE",
    2: "CAP_DAC_READ_SEARCH",
    19: "CAP_SYS_PTRACE",
    21: "CAP_SYS_ADMIN",
}
# Every capability set engine_drop_argv() empties. Any bit left in one is a problem:
# CAP_DAC_READ_SEARCH alone reads op's config, CAP_SYS_PTRACE helps read its memory.
CAP_SETS = ("CapEff", "CapPrm", "CapInh", "CapAmb", "CapBnd")


def _op_uid() -> int | None:
    """The op user's uid (FW_OP_USER, default fwop), or None when there is no such user."""
    user = account(os.environ.get(OP_USER_ENV) or DEFAULT_OP_USER)
    return user.pw_uid if user else None


def privilege_problem(status: str | None = None, euid: int | None = None) -> str | None:
    """Why this process is privileged, or None. Reads /proc/self/status.

    Unprivileged is what engine_drop_argv() gives: not root, not the op user, every
    capability set empty, and no_new_privs on. A missing capability line counts as a
    problem: the kernel always writes them, so a status without one is not trusted."""
    euid = os.geteuid() if euid is None else euid
    if euid == 0:
        return "runs as root"
    op_uid = _op_uid()
    if op_uid is not None and euid == op_uid:
        return "runs as the op user"
    if status is None:
        status = Path("/proc/self/status").read_text()
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    if "Uid" not in fields:
        return "has no Uid line in its status"
    columns = fields["Uid"].split()  # real, effective, saved, fs
    if len(columns) != 4 or not all(c.isascii() and c.isdigit() for c in columns):
        return "has a malformed Uid line in its status"
    uids = {int(u) for u in columns}
    if 0 in uids:
        return "may become root again (uid 0 is its real, saved or fs uid)"
    if op_uid in uids:
        return "may become the op user (its real, saved or fs uid)"
    for key in CAP_SETS:
        if key not in fields:
            return f"has no {key} line in its status"
        value = fields[key].strip()
        if not value or not all(c in string.hexdigits for c in value):
            return f"has a malformed {key} line in its status"
        caps = int(value, 16)
        if caps:
            held = [n for bit, n in sorted(CAP_NAMES.items()) if caps >> bit & 1]
            rest = caps & ~sum(1 << bit for bit in CAP_NAMES)
            named = ", ".join(held + ([f"bits {rest:#x}"] if rest else []))
            return f"holds {named} ({key})"
    if fields.get("NoNewPrivs", "0").strip() != "1":
        return "may gain privileges (no_new_privs is off)"
    return None


def assert_unprivileged(what: str) -> None:
    """The first call of every engine process (S2 merge condition): exit when it
    could become the op user and read the token."""
    problem = privilege_problem()
    if problem is not None:
        print(f"{what}: refusing to run engine code: this process {problem}", file=sys.stderr)
        raise SystemExit(126)


def browser_gate(environ: dict[str, str] | None = None) -> str | None:
    """None when a browser may launch: op is separated from our uid, or the owner
    accepted the risk on a desktop with FW_UNSAFE_SAME_UID_OP=1."""
    env = os.environ if environ is None else environ
    problem = op_separation()
    if problem is None or env.get(UNSAFE_SAME_UID_OP) == "1":
        return None
    return (
        f"browsers stay off: {problem}; a browser of this uid could read the token from"
        f" op's environment during a call (set {UNSAFE_SAME_UID_OP}=1 to accept that)"
    )


def opreap_python() -> list[str]:
    """Our interpreter, isolated (-I), writing no bytecode (-B). -I drops PYTHON*
    variables, so the core's private bytecode cache is passed with -X: bytecode in
    the store is never read or written."""
    argv = [sys.executable, "-I", "-B"]
    if sys.pycache_prefix:
        argv += ["-X", f"pycache_prefix={sys.pycache_prefix}"]
    return argv


def wipe(buf: bytearray | None) -> None:
    """Overwrite a token buffer in place (best effort: str copies made for op's
    environment are not reachable)."""
    if buf is not None:
        buf[:] = bytes(len(buf))


class TokenHolder:
    """The core child's copy of the token, fed from the launcher's pipe."""

    def __init__(self, environ: dict[str, str] | None = None) -> None:
        self._token: bytearray | None = None
        self._lock = threading.Lock()
        self._on_change: list[Callable[[], None]] = []
        self.connect_host = connect_host(os.environ if environ is None else environ)
        self._connect: bytearray | None = None  # sent along with the service token
        self._connect_off_until = 0.0  # after a failure: service account only until then
        self.clock = time.monotonic

    def on_change(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Invalidate data read with the previous token, including on replacement."""
        with self._lock:
            self._on_change.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                self._on_change.remove(callback)

        return unsubscribe

    def set(self, token: bytes | bytearray | None) -> None:
        new = new_connect = None
        if token:
            # "service" or "service\nconnect" (see clean_tokens). A bad Connect line
            # costs Connect only, never the service token.
            service, _, connect = bytes(token).partition(b"\n")
            new = bytearray(service)
            if connect:
                try:
                    new_connect = bytearray(clean_token(connect))
                except ValueError:
                    LOG.warning("1Password Connect off: the token sent with ours is not a token")
            del service, connect
        with self._lock:
            old, self._token = self._token, new
            old_connect, self._connect = self._connect, new_connect
            self._connect_off_until = 0.0
            callbacks = tuple(self._on_change)
        wipe(old)
        wipe(old_connect)
        for callback in callbacks:
            callback()

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._token is not None

    @property
    def connect(self) -> str:
        """Connect state for status pages: off, missing (no token sent) or ready."""
        with self._lock:
            if self.connect_host is None:
                return "off"
            return "ready" if self._connect is not None else "missing"

    def follow(self, fd: int) -> threading.Thread:
        def loop() -> None:
            while True:
                try:
                    got = read_frame(fd)
                except OSError, ValueError:
                    got = None
                if got is None:
                    return
                self.set(got)

        t = threading.Thread(target=loop, name="token-pipe", daemon=True)
        t.start()
        return t

    def _frame(self) -> bytearray:
        with self._lock:
            token = self._token
            if token is None:
                raise SessionLocked("session locked: no service account token loaded")
            return bytearray(frame(bytes(token)))

    def op_env(self, allow: tuple[str, ...] = ("PATH", "HOME", "TMPDIR", "LANG")) -> dict[str, str]:
        """Environment for opreap and op: an allowlist, never the token (opreap
        reads that from its stdin and adds it to op's environment only)."""
        if not self.loaded:
            raise SessionLocked("session locked: no service account token loaded")
        env = {k: os.environ[k] for k in allow if k in os.environ}
        if OP_USER_ENV in os.environ:
            env[OP_USER_ENV] = os.environ[OP_USER_ENV]
        env.setdefault("HOME", "/tmp")  # noqa: S108 - op wants a home for its config dir
        # No cache: with caching on, op starts a background daemon that inherits this
        # environment, token included, and outlives the call and the lock.
        env["OP_CACHE"] = "false"
        return env

    def run_op(self, args: list[str], *, fresh: bool = False) -> bytes:
        """One op call. Reads go through Connect when it is set up, unless `fresh`
        asks for the service account (a value saved moments ago, which Connect may
        not have synced yet); a failed Connect call runs once more through the
        service account, never more."""
        env = self.op_env()  # locked comes first: no token, no op call
        if not shutil.which("op"):
            raise OpError("the 1Password CLI (op) is not installed here")
        if not fresh and connect_call(args):
            payload = self._connect_frame()
            if payload is not None:
                try:
                    return self._call(
                        args,
                        payload,
                        {**env, CONNECT_HOST_ENV: str(self.connect_host)},
                        CONNECT_TIMEOUT_S,
                    )
                except OpError as exc:
                    with self._lock:
                        self._connect_off_until = self.clock() + CONNECT_RETRY_S
                    LOG.warning("1Password Connect: %s; using the service account", exc)
        return self._call(args, self._frame(), env, OP_TIMEOUT_S)

    def _connect_frame(self) -> bytearray | None:
        """A frame with the Connect token, or None: Connect off, no token, or resting."""
        with self._lock:
            if self.connect_host is None or self._connect is None:
                return None
            if self.clock() < self._connect_off_until:
                return None
            return bytearray(frame(bytes(self._connect)))

    def _call(
        self, args: list[str], payload: bytearray, env: dict[str, str], timeout: int
    ) -> bytes:
        # opreap kills the daemon op leaves behind, which holds the token. It runs in
        # its own session, so a signal to our process group cannot cut it short; it
        # reaps on SIGTERM and when we die (PDEATHSIG). The token goes over its stdin.
        try:
            proc = subprocess.Popen(
                [*opreap_python(), "-m", "frankenweb.opreap", str(os.getpid()), str(timeout)]
                + ["op", "--cache=false", *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
        except BaseException:
            wipe(payload)
            raise
        try:
            out, err = proc.communicate(bytes(payload), timeout=timeout + 10)
        except subprocess.TimeoutExpired:
            proc.terminate()  # SIGTERM: opreap reaps before it exits; SIGKILL would not
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
            raise OpError(f"op {args[0]} timed out") from None
        finally:
            token = bytes(payload[4:]).decode()
            wipe(payload)
        if proc.returncode == 124:
            raise OpError(f"op {args[0]} timed out")
        if proc.returncode:
            first = (err.decode(errors="replace").strip().splitlines() or [""])[0]
            raise OpError(f"op {args[0]} failed: {redact(first, token)[:200]}")
        return out

    def whoami(self) -> dict:
        """Non-secret: which account and user type the token signs in as."""
        data = json.loads(self.run_op(["whoami", "--format", "json"]))
        return {k: data.get(k) for k in ("url", "user_type", "account_uuid") if k in data}

    def read(self, ref: str, *, fresh: bool = False) -> bytes:
        """op read <ref> into memory. The reference is not a secret; the answer is.
        `fresh` skips Connect (see run_op)."""
        if not ref.startswith("op://"):
            raise OpError("only op:// references")
        return self.run_op(["read", "--no-newline", ref], fresh=fresh)
