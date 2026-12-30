"""Run conversion and the page judge outside the request loop.

A timeout on a thread cannot interrupt a native parser. Use two independent,
single-process executors so a stalled page can be killed without losing another
call. Spawn a fresh interpreter to avoid inheriting the core's session memory.
Only stateless conversion adapters and page data cross the process boundary.
"""

import logging
import multiprocessing
import queue
import resource
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from ..hardening import no_dumps

MAX_BYTES = 20_000_000
ADDRESS_SPACE = 768 * 1024 * 1024
MAX_SECONDS = 10.0

_slots: queue.LifoQueue[ProcessPoolExecutor | None] = queue.LifoQueue()
for _ in range(2):
    _slots.put(None)


class LimitExceeded(Exception):
    """Do not retry a resource limit as a paid fetch."""


def check_size(text: str) -> None:
    if len(text) > MAX_BYTES or len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise LimitExceeded


def _set_limits() -> None:
    no_dumps()
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = ADDRESS_SPACE if hard == resource.RLIM_INFINITY else min(hard, ADDRESS_SPACE)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def run[T](job: Callable[[], T], seconds: float) -> T:
    """Called from a thread. Include queueing and startup in the deadline."""
    deadline = time.monotonic() + min(seconds, MAX_SECONDS)
    try:
        pool = _slots.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        raise LimitExceeded from None
    try:
        if pool is None:
            pool = ProcessPoolExecutor(
                max_workers=1,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_set_limits,
            )
        return pool.submit(job).result(timeout=max(0, deadline - time.monotonic()))
    except (TimeoutError, BrokenProcessPool, MemoryError) as exc:
        # Keep failures distinguishable in the service log. Native exception
        # messages and tracebacks may contain page data.
        logging.getLogger(__name__).warning("conversion stopped (%s)", type(exc).__name__)
        if pool is not None:
            pool.kill_workers()
            pool = None
        raise LimitExceeded from None
    finally:
        _slots.put(pool)
