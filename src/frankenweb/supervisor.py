"""Run child processes the way engines and the core child must run.

Every child starts in its own process group (a new session) with
PR_SET_PDEATHSIG, so it dies with its parent, and stopping it kills the whole
group, Chromium grandchildren included. It gets an empty environment plus an
allowlist. A worker child also gets pipes on stdin and stdout (MCP over
stdio, see frankenweb.workers) and a working directory of its own. A child
that keeps failing is restarted with backoff and stays down after
`max_starts` failed starts.

PDEATHSIG reaches the direct child only. In the container, init and the
container end with the launcher, so grandchildren go too; on a bare host, a
grandchild of a killed launcher can outlive it (the launcher's subreaper
covers the core's orphans while the launcher lives).

A descendant can leave the group: Playwright starts Chromium detached (setsid),
in a session and group of its own. kill_group therefore also signals every live
descendant of the child (a /proc walk by parent pid) and their groups. The walk
sees only an unbroken chain: once a process in it has exited (the child crashed,
or a driver died before its browser), its orphans belong to the nearest
subreaper. In the stack that is the launcher, whose reaper kills them within 2 s;
a bare run without the launcher leaves them to init.
"""

# Imported here, before any supervisor thread forks: a module that registers fork
# hooks (os.register_at_fork) while another thread is inside a fork gets its
# after_in_parent hook run without its before hook. concurrent.futures.thread, which
# asyncio.to_thread imports lazily, would then release the executor's global lock
# from under a submit() in another thread: "RuntimeError: release unlocked lock".
import concurrent.futures.thread  # noqa: F401
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from . import hardening

PR_SET_PDEATHSIG = 1
DEFAULT_ENV_ALLOW = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ")
# Never passed to an engine child, even when its allowlist names them: secrets reach
# engines only in a call body over a pipe.
SECRET_WORDS = (
    "PASSWORD",
    "BEARER",
    "PASSWD",
    "TOKEN",
    "SECRET",
    "KEY",
    "AUTH",
    "CREDENTIAL",
    "COOKIE",
    "SESSION",
    "PRIVATE",
    "CERT",
)
USERINFO = re.compile(r"[a-z][a-z0-9+.-]*://[^/?#@]*@", re.IGNORECASE)  # scheme://user:pass@
DENY_PREFIXES = ("OP_", "FW_")


def _pdeathsig() -> None:  # runs in the child between fork and exec
    # libc is loaded in the parent (see spawn): no dlopen after fork in a threaded
    # process, which can deadlock.
    libc = hardening.libc()
    if libc is not None:
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)


def least_env(allow: Sequence[str], extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in allow if k in os.environ}
    if extra:
        env.update(extra)
    return env


def engine_env(allow: Sequence[str], forced: Mapping[str, str] | None = None) -> dict[str, str]:
    """An engine child's environment: the allowlist minus anything that looks secret.

    A name like a secret, an OP_ or FW_ name, or a URL value with credentials in it
    (scheme://user:pass@host) is dropped. `forced` values are ours (a private HOME,
    switches) and win over the allowlist."""
    env = {
        k: v
        for k, v in least_env(allow).items()
        if not k.upper().startswith(DENY_PREFIXES)
        and not any(w in k.upper() for w in SECRET_WORDS)
        and not USERINFO.search(v)
    }
    if forced:
        env.update(forced)
    return env


def spawn(
    argv: Sequence[str],
    env: Mapping[str, str],
    pass_fds: Sequence[int] = (),
    stdout: int | None = None,
    stderr: int | None = None,
    stdin: int | None = subprocess.DEVNULL,
    cwd: str | None = None,
) -> subprocess.Popen:
    hardening.libc()  # load before the fork
    return subprocess.Popen(
        list(argv),
        env=dict(env),
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        pass_fds=tuple(pass_fds),
        start_new_session=True,
        preexec_fn=_pdeathsig,  # noqa: PLW1509 - no threads touch state the hook needs
    )


def descendants(pid: int) -> set[int]:
    """Every live process below pid (by parent pid), whatever its session or group."""
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as f:
                ppid = int(f.read().rsplit(b")", 1)[1].split()[1])
        except OSError, ValueError, IndexError:
            continue
        children.setdefault(ppid, []).append(int(entry))
    found: set[int] = set()
    todo = [pid]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


def _signal_all(groups: set[int], pids: set[int], sig: int) -> None:
    own = os.getpgrp()
    for pgid in groups:
        if pgid > 1 and pgid != own:
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError, PermissionError:
                pass
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError, PermissionError:
            pass


def kill_group(proc: subprocess.Popen, grace_s: float = 5.0) -> None:
    """SIGTERM the child's process group and every live descendant, then SIGKILL them.

    The grace is the child's: the SIGKILL follows as soon as the child itself has
    exited, so a grandchild gets its SIGTERM but in practice no time to clean up."""
    if proc.poll() is not None:
        _reap_group(proc.pid)  # its orphans are the nearest subreaper's (module docstring)
        return
    tree = descendants(proc.pid)
    groups = {proc.pid} | {_pgid(p) for p in tree}
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    _signal_all(groups - {proc.pid}, tree, signal.SIGTERM)
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass
    _signal_all(groups, tree, signal.SIGKILL)
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass


def _pgid(pid: int) -> int:
    try:
        return os.getpgid(pid)
    except ProcessLookupError:
        return 0


def _reap_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        pass


@dataclass
class Managed:
    """One supervised child with health checks and restart backoff."""

    name: str
    make_argv: Callable[[], Sequence[str]]
    make_env: Callable[[], Mapping[str, str]]
    health: Callable[[], bool] | None = None
    make_fds: Callable[[], Sequence[int]] = lambda: ()
    on_start: Callable[[subprocess.Popen], None] | None = None
    pipes: bool = False  # stdin and stdout are pipes to us (a worker speaking MCP)
    cwd: str | None = None
    max_starts: int = 3
    backoff_s: Sequence[float] = (1.0, 3.0, 10.0)
    health_every_s: float = 60.0
    start_timeout_s: float = 60.0  # starting, never healthy: killed and counted as failed
    stable_s: float = 60.0  # up this long before the failed-start count resets
    proc: subprocess.Popen | None = None
    state: str = "stopped"  # stopped, starting, up, down
    last_error: str = ""
    failed_starts: int = 0
    _started_at: float = 0.0
    _up_since: float = 0.0
    _kill_reason: str = ""
    _stop: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _thread: threading.Thread | None = None
    _control: threading.RLock = field(default_factory=threading.RLock)

    def start(self) -> None:
        with self._control:
            # A control command can start the core while run() still waits for op.
            if self._thread is not None and self._thread.is_alive() and not self._stop.is_set():
                return
            self._stop.clear()
            self.failed_starts = 0
            self._thread = threading.Thread(target=self._loop, name=f"sup-{self.name}", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._control:
            # The child's PDEATHSIG fires when the loop thread that started it exits, and
            # the loop exits once _stop is set. The lock keeps it alive until kill_group has
            # walked the child's tree: a child killed first orphans its setsid descendants.
            with self._lock:
                self._stop.set()
                if self.proc is not None:
                    kill_group(self.proc)
                self.state = "stopped"
            if self._thread is not None:
                self._thread.join(timeout=15)

    def restart(self) -> None:
        with self._control:
            self.stop()
            self.start()

    def kill(self, proc: subprocess.Popen, reason: str) -> None:
        """Kill a child from outside the loop (a wedged or broken channel). If it is the
        current child, the reason is its exit reason and the exit counts as a failed start."""
        with self._lock:
            if proc is self.proc and proc.poll() is None:
                self._kill_reason = reason[:500]
        kill_group(proc, grace_s=0.5)

    def _launch(self) -> subprocess.Popen:
        fds: list[int] = []
        try:
            fds = list(self.make_fds())
            if self.pipes:
                return spawn(
                    self.make_argv(),
                    self.make_env(),
                    pass_fds=fds,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    cwd=self.cwd,
                )
            return spawn(self.make_argv(), self.make_env(), pass_fds=fds, cwd=self.cwd)
        finally:
            for fd in fds:
                os.close(fd)

    def _loop(self) -> None:
        try:
            self._run()
        finally:
            with self._lock:  # wait out a stop() that is still killing (see stop)
                pass

    def _run(self) -> None:
        last_health = 0.0
        while not self._stop.is_set():
            with self._lock:
                if self._stop.is_set():
                    return
                launch = self.proc is None or self.proc.poll() is not None
                if launch:
                    if self.proc is not None:
                        if self._kill_reason:
                            self.last_error, self._kill_reason = self._kill_reason, ""
                        elif not self.last_error.startswith(("health", "never healthy")):
                            self.last_error = f"exited with {self.proc.returncode}"
                        kill_group(self.proc)
                        if self._up_since and time.monotonic() - self._up_since >= self.stable_s:
                            self.failed_starts = 0  # it ran fine for a while
                        self.failed_starts += 1
                        self._up_since = 0.0
                    if self.failed_starts >= self.max_starts:
                        self.state = "down"
                        return
            if launch:
                # stop() must be able to take the lock and interrupt this wait.
                if self.failed_starts:
                    delay = self.backoff_s[min(self.failed_starts, len(self.backoff_s)) - 1]
                    if self._stop.wait(delay):
                        return
                with self._lock:
                    if self._stop.is_set():
                        return
                    self.state = "starting"
                    try:
                        self._started_at = time.monotonic()
                        self.proc = self._launch()
                    except Exception as exc:  # noqa: BLE001 - any failure is a failed start
                        self.last_error = f"start: {type(exc).__name__}: {exc}"[:500]
                        self.failed_starts += 1
                        self.proc = None
                        continue
                    if self.on_start:
                        self.on_start(self.proc)
                    last_health = 0.0
            now = time.monotonic()
            if self.health is not None and now - last_health >= (
                self.health_every_s if self.state == "up" else 1.0
            ):
                last_health = now
                ok = False
                try:
                    ok = self.health()
                except Exception as exc:  # noqa: BLE001 - any failure is a failed check
                    self.last_error = f"health: {type(exc).__name__}"
                if ok:
                    if self.state != "up":
                        self._up_since = now
                    self.state = "up"
                elif self.state == "up":
                    self.last_error = "health check failed"
                    with self._lock:
                        if self.proc is not None:
                            kill_group(self.proc)
                elif self.state == "starting" and now - self._started_at >= self.start_timeout_s:
                    self.last_error = f"never healthy within {self.start_timeout_s:g} s"
                    with self._lock:
                        if self.proc is not None:
                            kill_group(self.proc)
            elif self.health is None and self.state == "starting":
                self.state = "up"
                self._up_since = now
            if self.state == "up" and self._up_since and now - self._up_since >= self.stable_s:
                self.failed_starts = 0
            self._stop.wait(0.5)

    def status(self) -> dict:
        return {
            "name": self.name,
            "state": self.state,
            "pid": self.proc.pid if self.proc and self.proc.poll() is None else None,
            "failed_starts": self.failed_starts,
            "last_error": self.last_error,
        }
