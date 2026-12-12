"""Run one op command, then kill whatever it left behind.

op forks a background `op daemon`, even with --cache=false. The daemon
inherits op's environment, the service account token included, and outlives
both the call and a later lock. This wrapper makes itself a child subreaper,
so orphaned descendants of op are re-parented to it instead of to init. When
op exits, when the wrapper is signalled (SIGTERM, SIGINT, SIGHUP) and when its
parent dies (PDEATHSIG), it kills every process still under it and exits.

The caller starts it in a new session, so a signal to the caller's process
group does not reach it before it can reap.

    python -I -m frankenweb.opreap <parent-pid> <timeout-seconds> op <args...>
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

from . import hardening

PR_SET_CHILD_SUBREAPER = 36
PR_SET_PDEATHSIG = 1
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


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
    code = 125
    try:
        if not stopped:
            proc = subprocess.Popen(cmd)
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
