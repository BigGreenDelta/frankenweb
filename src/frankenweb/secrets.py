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
as root without CAP_SYS_PTRACE and opreap runs op as its own user (fwop): a
process of the core's uid cannot read another uid's /proc/<pid>/environ, and the
browsers the core's engines launch run as fw with no capabilities
(frankenweb.kinds.browsers), so they cannot either. `op_separation()` says
whether that holds; browsers refuse to launch where it does not (a plain `uv
run` on a desktop, where op runs under the caller's uid). Swap is the one way
left to disk: the stack assumes a host without swap for the container, or
encrypted swap.

Pipe frames: 4-byte big-endian length, then the token. Length 0 clears it.
"""

import json
import os
import pwd
import shutil
import struct
import subprocess
import sys
import threading
from pathlib import Path

TOKEN_ENV = "OP_SERVICE_ACCOUNT_TOKEN"  # noqa: S105 - the variable name, not a secret
OP_TIMEOUT_S = 30
MAX_TOKEN = 16384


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


def clean_token(raw: bytes) -> bytes:
    token = raw.strip().strip(b"\xef\xbb\xbf").strip()
    if not token or len(token) > MAX_TOKEN or any(c < 0x21 or c > 0x7E for c in token):
        raise ValueError("that is not a service account token (empty, too long or not ASCII)")
    return token


UNSAFE_SAME_UID_OP = "FW_UNSAFE_SAME_UID_OP"
OP_USER_ENV = "FW_OP_USER"  # also read by opreap
DEFAULT_OP_USER = "fwop"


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
    try:
        user = pwd.getpwnam(name)
    except KeyError:
        return f"there is no user {name!r} to run op as"
    if user.pw_uid == 0 or user.pw_gid == 0:
        return f"user {name!r} is root"
    return None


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

    def __init__(self) -> None:
        self._token: bytearray | None = None
        self._lock = threading.Lock()

    def set(self, token: bytes | bytearray | None) -> None:
        new = bytearray(token) if token else None
        with self._lock:
            old, self._token = self._token, new
        wipe(old)

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._token is not None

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

    def run_op(self, args: list[str]) -> bytes:
        env = self.op_env()  # locked comes first: no token, no op call
        if not shutil.which("op"):
            raise OpError("the 1Password CLI (op) is not installed here")
        payload = self._frame()
        # opreap kills the daemon op leaves behind, which holds the token. It runs in
        # its own session, so a signal to our process group cannot cut it short; it
        # reaps on SIGTERM and when we die (PDEATHSIG). The token goes over its stdin.
        proc = subprocess.Popen(
            [*opreap_python(), "-m", "frankenweb.opreap", str(os.getpid()), str(OP_TIMEOUT_S)]
            + ["op", "--cache=false", *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(bytes(payload), timeout=OP_TIMEOUT_S + 10)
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

    def read(self, ref: str) -> bytes:
        """op read <ref> into memory. The reference is not a secret; the answer is."""
        if not ref.startswith("op://"):
            raise OpError("only op:// references")
        return self.run_op(["read", "--no-newline", ref])
