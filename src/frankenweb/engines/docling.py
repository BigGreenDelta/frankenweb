"""A CPU DocParser. A fresh interpreter bounds native memory and cancellation."""

import asyncio
import contextlib
import itertools
import os
import sys
import time
from collections.abc import Mapping
from urllib.parse import urlsplit

from ..envelope.budget import MAX_BYTES
from ..workers.client import drop_argv
from .base import EngineContext, EngineReply, Health, ParseOpts

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# Only an explicit conversion failure permits a URL retry. A launcher can
# itself exit with status 1 before the interpreter starts.
INCOMPLETE = 4
# A crawl reads 3 URLs at once by default and 16 at most.
MAX_WORKERS = 16


def workers(env: Mapping[str, str] | None = None) -> int:
    """Concurrent conversions: DOCLING_WORKERS (1 to 16), else 1. A child parses
    with up to 4 threads under a 2 GiB address-space limit, and the readiness probe
    has one more slot of its own. The CPU count says nothing about free memory or a
    CPU quota, so more slots come only from an explicit setting."""
    env = os.environ if env is None else env
    try:
        found = int(env.get("DOCLING_WORKERS", "").strip() or 0)
    except ValueError:
        found = 0
    return min(found, MAX_WORKERS) if found >= 1 else 1


def _command(mode: str, version: str) -> list[str]:
    drop, user = drop_argv()
    return [
        *drop[:-1],
        "--pdeathsig=KILL",
        "--",
        sys.executable,
        "-IB",
        "-m",
        "frankenweb.engines._docling",
        mode,
        version,
        "dropped" if user is not None else "same-uid",
    ]


def _same_reason(one: BaseException, other: BaseException) -> bool:
    """Whether two cancellations carry the same reason. Exact built-in strings
    compare by value and any other payload by identity, so no caller code runs."""
    return len(one.args) == len(other.args) and all(
        mine is theirs or (type(mine) is str and type(theirs) is str and mine == theirs)
        for mine, theirs in zip(one.args, other.args, strict=True)
    )


def _link(cancels: list[asyncio.CancelledError]) -> None:
    """Chain the cancellations in order of arrival. A loop of its own keeps them
    out of the settling frame, which their tracebacks reference."""
    for earlier, later in itertools.pairwise(cancels):
        later.__context__ = earlier


async def _settle[T](task: asyncio.Future[T]) -> asyncio.CancelledError | None:
    """Wait until the task is done, however often the caller is cancelled meanwhile.

    Returns the caller's cancellation, or None, so the caller can clean up first and
    raise it afterwards. That is the exception that arrived, with its reason, so
    asyncio and AnyIO deadlines and scopes still recognise it. Each distinct reason
    is kept once, at its latest arrival, chained in order of arrival, and the latest
    is returned: an AnyIO scope that cancels again on every loop turn keeps one
    link, not one per turn. The task's own outcome is left for the caller to read.
    Stored exceptions are released on the way out, since their tracebacks reference
    this frame. The shield covers a plain completion future, not the task: some
    CPython 3.14 releases report the task's exception to the loop's exception
    handler once a shield of it is cancelled, though the caller reads it. Like a
    shield, it marks the task's exception as read, so a caller that raises its own
    cancellation instead leaves no unread exception behind."""
    cancels: list[asyncio.CancelledError] = []
    finished = task.get_loop().create_future()

    def done(fut: asyncio.Future[T]) -> None:
        if not fut.cancelled():
            fut.exception()
        if not finished.done():
            finished.set_result(None)

    task.add_done_callback(done)
    while not task.done():
        try:
            await asyncio.shield(finished)
        except asyncio.CancelledError as exc:
            cancels[:] = [seen for seen in cancels if not _same_reason(exc, seen)]
            cancels.append(exc)
    try:
        _link(cancels)
        return cancels[-1] if cancels else None
    finally:
        cancels.clear()


async def _reap(proc: asyncio.subprocess.Process) -> None:
    """Kill the child, drain its pipes and wait for it, even when cancelled again.

    The caller holds its slot and completion future until this returns, so no other
    conversion starts and stop() does not return before the child is gone. A
    cancellation that arrives meanwhile is raised once the child is reaped. SIGKILL
    and the parent-death signal bound the wait."""
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    drain = asyncio.ensure_future(proc.communicate())
    cancel = await _settle(drain)
    if cancel is not None:
        try:
            raise cancel
        finally:
            cancel = None  # the traceback references this frame
    drain.result()


class Docling:
    caps = frozenset({"pdf", "docx"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        self.parallel = workers()
        # Conversions share a bounded pool. The readiness probe has its own slot, so
        # neither waits for the other and at most parallel + 1 children are alive.
        self._slots = asyncio.Semaphore(self.parallel)
        self._probe = asyncio.Lock()
        self._stopped = False
        self._children: set[asyncio.subprocess.Process] = set()
        self._running: set[asyncio.Future[None]] = set()

    async def start(self) -> None:
        self._stopped = False

    async def stop(self) -> None:
        self._stopped = True
        for child in list(self._children):
            if child.returncode is None:
                child.kill()
        # Each conversion drains its pipes and reaps its child before it finishes.
        if self._running:
            await asyncio.wait(list(self._running))

    async def _run(self, mode: str, raw: bytes, seconds: float) -> tuple[int, bytes]:
        gate = self._probe if mode == "check" else self._slots
        done = asyncio.get_running_loop().create_future()
        self._running.add(done)
        try:
            deadline = time.monotonic() + seconds
            async with asyncio.timeout(seconds), gate:
                return await self._spawn(mode, raw, deadline)
        finally:
            self._running.discard(done)
            done.set_result(None)

    async def _spawn(self, mode: str, raw: bytes, deadline: float) -> tuple[int, bytes]:
        if self._stopped:
            raise asyncio.CancelledError
        # The launch runs in a task of its own that no cancellation interrupts. A
        # cancelled launch closes its half-started child and waits for it only
        # once, so a second cancellation would release the slot and stop() while
        # that child still runs. Eager start forks in this step, as a plain await
        # would. A child that starts is tracked and reaped below. The loop is named:
        # some CPython 3.14 releases fail an eager Task built without one.
        launch = asyncio.Task(
            asyncio.create_subprocess_exec(
                *_command(mode, self.version),
                env={
                    "DOCLING_DEADLINE": str(deadline),
                    "HF_HUB_OFFLINE": "1",
                    "PYTHON_DOTENV_DISABLED": "1",
                    "OPENBLAS_NUM_THREADS": "1",
                    "MALLOC_ARENA_MAX": "2",
                },
                cwd="/",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            ),
            loop=asyncio.get_running_loop(),
            eager_start=True,
        )
        cancel = await _settle(launch)
        if cancel is not None and (launch.cancelled() or launch.exception() is not None):
            try:
                raise cancel
            finally:
                cancel = None  # the traceback references this frame
        proc = launch.result()
        self._children.add(proc)
        try:
            if cancel is not None:
                try:
                    raise cancel
                finally:
                    cancel = None
            if self._stopped:
                raise asyncio.CancelledError
            data, _ = await proc.communicate(raw)
            if self._stopped:
                raise asyncio.CancelledError
            return await proc.wait(), data
        finally:
            try:
                if proc.returncode is None:
                    await _reap(proc)
            finally:
                self._children.discard(proc)

    async def health(self) -> Health:
        if self._stopped:
            return Health(False, "stopped")
        try:
            code, data = await self._run("check", b"", 10)
        except OSError:
            return Health(False, "Docling probe unavailable")
        ready = code == 0 and data == b"ready"
        return Health(ready, "native PDF and DOCX" if ready else "Docling unavailable")

    async def parse(
        self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
    ) -> EngineReply:
        opts = opts or ParseOpts()
        if len(raw) > MAX_BYTES:
            return EngineReply("too_large", None, url)
        if raw.lstrip().startswith(b"%PDF-"):
            mode, content = ("ocr" if opts.ocr else "pdf"), PDF
        elif raw.startswith(b"PK\x03\x04") and (
            mime.partition(";")[0].lower() == DOCX or urlsplit(url).path.lower().endswith(".docx")
        ):
            mode, content = "docx", DOCX
        else:
            return EngineReply("failed", None, url, error="unsupported document")
        try:
            code, data = await self._run(mode, raw, opts.timeout_s)
        except TimeoutError:
            raise
        except OSError:
            return EngineReply("blocked", None, url, error="Docling launch refused")
        if code == 2 or len(data) > MAX_BYTES:
            return EngineReply("too_large", None, url)
        if code not in (0, INCOMPLETE):
            return EngineReply("blocked", None, url, error="Docling worker unavailable")
        if code == INCOMPLETE or not data.strip():
            return EngineReply("failed", None, url, error="incomplete Docling conversion")
        return EngineReply("ok", 200, url, content, markdown=data.decode())
