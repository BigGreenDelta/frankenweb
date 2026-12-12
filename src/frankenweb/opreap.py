"""Run one op command, then kill whatever it left behind.

op forks a background `op daemon`, even with --cache=false. The daemon
inherits op's environment, the service account token included, and outlives
both the call and a later lock. This wrapper makes itself a child subreaper,
so orphaned descendants of op are re-parented to it instead of to init. Once
op exits, it kills every process still under it and exits with op's code.

    python -I -m frankenweb.opreap <timeout-seconds> op <args...>
"""

import ctypes
import os
import signal
import subprocess
import sys
from pathlib import Path

PR_SET_CHILD_SUBREAPER = 36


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
    if len(argv) < 2:
        print("usage: opreap <timeout-seconds> <command> [args...]", file=sys.stderr)
        return 2
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        print("opreap: cannot become a child subreaper", file=sys.stderr)
        return 125
    try:
        code = subprocess.run(argv[1:], timeout=float(argv[0])).returncode  # noqa: S603
    except subprocess.TimeoutExpired:
        print(f"opreap: {argv[1]} timed out", file=sys.stderr)
        code = 124
    finally:
        reap_all()
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
