"""Keep the token out of core dumps and away from same-uid memory reads.

Every process that holds the 1Password Connect token calls `no_dumps()` early:
RLIMIT_CORE 0 (inherited by children such as op) and PR_SET_DUMPABLE 0, which
also stops other same-uid processes from reading /proc/<pid>/mem or environ.
The dumpable flag resets on exec, so each process sets it for itself.
"""

import ctypes
import functools
import resource

PR_SET_DUMPABLE = 4


@functools.cache
def libc() -> ctypes.CDLL | None:
    try:
        return ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError:
        return None


def no_dumps() -> bool:
    """Returns True when both limits are in place."""
    ok = True
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except OSError, ValueError:
        ok = False
    lib = libc()
    if lib is None or lib.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        ok = False
    return ok
