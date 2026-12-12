"""The 1Password Service Account token, held in memory only.

Path of the token: a loader on the host pipes it into `fw secrets load`
(stdin), which hands it to the launcher over the control socket. The launcher
keeps it in process memory and writes it to the core child over a pipe (the
FW_TOKEN_FD descriptor). The core puts it only into the environment of each
`op` call: the opreap wrapper and the op child under it, both gone when the
call ends (opreap also kills the daemon op forks). It is never in argv, a
file, the compose config, a log or the cache.

Pipe frames: 4-byte big-endian length, then the token. Length 0 clears it.
"""

import json
import os
import shutil
import struct
import subprocess
import sys
import threading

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


def clean_token(raw: bytes) -> bytes:
    token = raw.strip().strip(b"\xef\xbb\xbf").strip()
    if not token or len(token) > MAX_TOKEN or any(c < 0x21 or c > 0x7E for c in token):
        raise ValueError("that is not a service account token (empty, too long or not ASCII)")
    return token


class TokenHolder:
    """The core child's copy of the token, fed from the launcher's pipe."""

    def __init__(self) -> None:
        self._token: bytes | None = None
        self._lock = threading.Lock()

    def set(self, token: bytes | None) -> None:
        with self._lock:
            self._token = token or None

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

    def op_env(self, allow: tuple[str, ...] = ("PATH", "HOME", "TMPDIR", "LANG")) -> dict[str, str]:
        """Environment for one op child: an allowlist plus the token."""
        with self._lock:
            token = self._token
        if token is None:
            raise SessionLocked("session locked: no service account token loaded")
        env = {k: os.environ[k] for k in allow if k in os.environ}
        env.setdefault("HOME", "/tmp")  # noqa: S108 - op wants a home for its config dir
        env[TOKEN_ENV] = token.decode()
        # No cache: with caching on, op starts a background daemon that inherits this
        # environment, token included, and outlives the call and the lock.
        env["OP_CACHE"] = "false"
        return env

    def run_op(self, args: list[str]) -> bytes:
        env = self.op_env()  # locked comes first: no token, no op call
        if not shutil.which("op"):
            raise OpError("the 1Password CLI (op) is not installed here")
        try:
            # opreap kills the daemon op leaves behind, which holds the token.
            done = subprocess.run(
                [sys.executable, "-I", "-m", "frankenweb.opreap", str(OP_TIMEOUT_S)]
                + ["op", "--cache=false", *args],
                capture_output=True,
                timeout=OP_TIMEOUT_S + 10,
                stdin=subprocess.DEVNULL,
                env=env,
            )
        except subprocess.TimeoutExpired:
            raise OpError(f"op {args[0]} timed out") from None
        if done.returncode == 124:
            raise OpError(f"op {args[0]} timed out")
        if done.returncode:
            first = (done.stderr.decode(errors="replace").strip().splitlines() or [""])[0]
            raise OpError(f"op {args[0]} failed: {first[:200]}")
        return done.stdout

    def whoami(self) -> dict:
        """Non-secret: which account and user type the token signs in as."""
        data = json.loads(self.run_op(["whoami", "--format", "json"]))
        return {k: data.get(k) for k in ("url", "user_type", "account_uuid") if k in data}

    def read(self, ref: str) -> bytes:
        """op read <ref> into memory. The reference is not a secret; the answer is."""
        if not ref.startswith("op://"):
            raise OpError("only op:// references")
        return self.run_op(["read", "--no-newline", ref])
