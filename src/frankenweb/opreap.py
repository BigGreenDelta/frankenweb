"""Run one op command, then kill whatever it left behind.

op forks a background `op daemon`, even with --cache=false. The daemon
inherits op's environment, the service account token included, and outlives
both the call and a later lock. This wrapper makes itself a child subreaper,
so orphaned descendants of op are re-parented to it instead of to init. When
op exits, when the wrapper is signalled (SIGTERM, SIGINT, SIGHUP) and when its
parent dies (PDEATHSIG), it kills every process still under it and exits.

The caller starts it in a new session, so a signal to the caller's process
group does not reach it before it can reap.

With FW_OP_CONNECT_HOST in its environment (an https URL), the frame holds a
1Password Connect token and op gets OP_CONNECT_HOST and OP_CONNECT_TOKEN;
without it, the frame holds the service account token. Never both.

The token arrives as one frame on stdin (see secrets.frame), read only after
this process is non-dumpable, and goes only into the command's environment.
It is never in this process's own environment: exec resets the dumpable flag,
so a token passed in the environment would be readable by any process of the
same uid (a browser, in the container) until the interpreter had started.

In the container (root, no CAP_SYS_PTRACE) op runs as its own user, fwop
(FW_OP_USER): uid, gid and groups all switch before the exec, with HOME and
TMPDIR in fwop's private home. The browsers run as fw with no capabilities
(frankenweb.kinds.browsers) and cannot read another uid's /proc/<pid>/environ,
so they do not see the token during a call. A root process can: with CAP_SETUID
it can become fwop. So no process but the launcher, the core and this wrapper
may run as root (see the S2 merge condition in frankenweb.secrets). As root, an
op user that is missing, root, our own uid, or shares the browser user's uid,
group or home is an error: op never runs then. Not as root (a plain `uv run`),
op runs under the caller's uid; secrets.op_separation() reports that, and
browsers stay off there.

    python -I -m frankenweb.opreap <parent-pid> <timeout-seconds> op <args...>  < frame
"""

import os
import pwd
import signal
import subprocess
import sys
from pathlib import Path

from . import hardening
from .secrets import (
    CONNECT_HOST_ENV,
    CONNECT_VARS,
    DEFAULT_OP_USER,
    OP_USER_ENV,
    TOKEN_ENV,
    op_user_problem,
    read_frame,
    wipe,
)

PR_SET_CHILD_SUBREAPER = 36
PR_SET_PDEATHSIG = 1
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def op_user() -> pwd.struct_passwd | None:
    """The user op runs as: None when we are not root (no switch is possible)."""
    if os.geteuid() != 0:
        return None
    name = os.environ.get(OP_USER_ENV) or DEFAULT_OP_USER
    user = pwd.getpwnam(name)  # KeyError when missing: the caller refuses to run op
    problem = op_user_problem(user)
    if problem is not None:
        raise KeyError(problem)
    return user


def user_name(user: pwd.struct_passwd | None) -> str:
    return user.pw_name if user is not None else "the caller"


def children(pid: int) -> list[int]:
    found = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = stat.read_text()
        except OSError:
            continue
        # The command name sits in brackets and may hold spaces: the ppid follows it.
        fields = text[text.rindex(")") + 2 :].split()
        if int(fields[1]) == pid:
            found.append(int(stat.parent.name))
    return found


def child_setup(
    user: pwd.struct_passwd | None, env: dict[str, str], token: bytearray
) -> tuple[dict[str, str], dict]:
    """op's environment and the Popen arguments that switch it to its user."""
    switch: dict = {}
    if user is not None:
        env["HOME"] = user.pw_dir
        env["TMPDIR"] = os.path.join(user.pw_dir, "tmp")  # not /tmp: no one can squat it
        env["USER"] = env["LOGNAME"] = user.pw_name
        switch = {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": []}
    # One sign-in method per call: op prefers Connect over the service account when
    # both are set, so the other method's variables never reach it.
    host = env.pop(CONNECT_HOST_ENV, "")
    for name in (TOKEN_ENV, *CONNECT_VARS):
        env.pop(name, None)
    if host:
        if not host.startswith("https://"):
            raise ValueError("Connect host is not https")
        env["OP_CONNECT_HOST"] = host
        env["OP_CONNECT_TOKEN"] = token.decode()
    else:
        env[TOKEN_ENV] = token.decode()
    return env, switch


def reap_all() -> int:
    """Kill and wait for every child; the orphans of those land here too."""
    killed = 0
    for _ in range(50):
        left = children(os.getpid())
        if not left:
            break
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except ProcessLookupError:
                pass
        for pid in left:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
    return killed


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: opreap <parent-pid> <timeout-seconds> <command> [args...]", file=sys.stderr)
        return 2
    parent, timeout, cmd = int(argv[0]), float(argv[1]), argv[2:]
    stopped: list[int] = []
    proc: subprocess.Popen | None = None

    def stop(signum: int, _frame: object) -> None:
        # No exception here: the reap below must always run.
        stopped.append(signum)
        if proc is not None:
            proc.kill()

    for sig in STOP_SIGNALS:
        signal.signal(sig, stop)
    hardening.no_dumps()
    libc = hardening.libc()
    if libc is None or libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        print("opreap: cannot become a child subreaper", file=sys.stderr)
        return 125
    libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
    if os.getppid() != parent:  # the caller died before PDEATHSIG was armed
        return 125
    try:
        got = read_frame(sys.stdin.fileno())
    except OSError, ValueError:
        got = None
    if not got:
        print("opreap: no token frame on stdin", file=sys.stderr)
        return 125
    token = bytearray(got)
    del got
    try:
        user = op_user()
    except KeyError as exc:
        wipe(token)
        print(f"opreap: no user to run op as ({exc}); refusing to run it as root", file=sys.stderr)
        return 125
    code = 125
    try:
        if not stopped:
            try:
                env, switch = child_setup(user, dict(os.environ), token)
            except ValueError as exc:
                print(f"opreap: {exc}", file=sys.stderr)
                return 125
            finally:
                wipe(token)
            try:
                proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, **switch)
            except OSError as exc:  # no CAP_SETUID, or no op binary
                print(f"opreap: cannot start {cmd[0]} as {user_name(user)}: {exc}", file=sys.stderr)
                return 126
            finally:
                del env
            if stopped:  # a signal landed between the check and the assignment
                proc.kill()
            try:
                code = proc.wait(timeout)
            except subprocess.TimeoutExpired:
                print(f"opreap: {cmd[0]} timed out", file=sys.stderr)
                proc.kill()
                proc.wait()
                code = 124
    finally:
        reap_all()
    return 128 + stopped[0] if stopped else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
