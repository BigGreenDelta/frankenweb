"""A read cancelled while its child is still being created keeps its gate.

The launch is wrapped so that it parks after the fork until the test opens the
gate. Like CPython, the wrapper reacts to a cancellation by closing the half-started
child and waiting for it under one shield; here that wait lasts until the hold
event is set. A second cancellation then interrupts the shielded wait. The engine
must still hold its slot or probe lock and keep stop() waiting until the child is
reaped, for conversions and readiness probes alike.
"""

import asyncio
import gc
import os
import sys
from collections.abc import Iterator
from typing import Any, Literal

import pytest

from frankenweb.engines import docling
from frankenweb.engines.base import EngineContext, EngineReply, Health, ParseOpts
from frankenweb.engines.docling import PDF, Docling

VERSION = "2.150.1"
URL = "https://example.invalid/file.pdf"
CHILD = """
import sys
sys.stdin.buffer.read()
sys.stdout.write("ready" if sys.argv[1] == "check" else "converted")
"""
REAL = asyncio.create_subprocess_exec

type Method = Literal["parse", "health"]


class Launch:
    def __init__(self) -> None:
        self.gate = asyncio.Event()  # creation finishes
        self.hold = asyncio.Event()  # a cancelled creation finishes closing its child
        self.launched: list[str] = []
        self.procs: list[asyncio.subprocess.Process] = []
        self.parked = 0
        self.refuse = False

    def command(self, mode: str, _version: str) -> list[str]:
        self.launched.append(mode)
        return [sys.executable, "-Ic", CHILD, mode]

    async def __call__(self, *argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        if self.refuse:
            self.parked += 1
            await self.gate.wait()
            raise OSError("launch refused")
        proc = await REAL(*argv, **kwargs)
        self.procs.append(proc)
        self.parked += 1
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            await asyncio.shield(self._close(proc))
            raise
        return proc

    async def _close(self, proc: asyncio.subprocess.Process) -> None:
        await self.hold.wait()
        proc.kill()
        await proc.wait()

    def release(self) -> None:
        self.gate.set()
        self.hold.set()


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> Iterator[Launch]:
    found = Launch()
    monkeypatch.setattr(docling, "_command", found.command)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", found)
    monkeypatch.setenv("DOCLING_WORKERS", "1")
    yield found


def read(parser: Docling, method: Method, timeout: float = 30) -> asyncio.Task[Any]:
    if method == "health":
        return asyncio.create_task(parser.health())
    return asyncio.create_task(parser.parse(b"%PDF-1.7", PDF, URL, ParseOpts(timeout_s=timeout)))


async def until(check: Any, seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.01)


async def parked(launch: Launch, count: int = 1) -> None:
    await until(lambda: launch.parked == count)


def reaped(proc: asyncio.subprocess.Process) -> bool:
    try:
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return proc.returncode is not None
    return False


def only_this_task() -> bool:
    return asyncio.all_tasks() == {asyncio.current_task()}


async def cancel(task: asyncio.Task[Any], times: int) -> None:
    for _ in range(times):
        task.cancel()
        await asyncio.sleep(0)  # the next one lands in the cleanup of the previous one


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("times", [1, 2])
def test_cancel_during_creation_keeps_the_gate(launch: Launch, method: Method, times: int) -> None:
    parser = Docling(EngineContext("docling", VERSION))

    async def check() -> None:
        first = read(parser, method)
        await parked(launch)
        queued = read(parser, method)
        await cancel(first, times)
        await asyncio.sleep(0.2)
        assert not first.done() and not queued.done()
        assert len(launch.launched) == 1, "the queued read took the gate early"
        assert len(parser._running) == 2
        (proc,) = launch.procs
        launch.release()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert reaped(proc), "the cancelled read returned before its child was reaped"
        result = await asyncio.wait_for(queued, 10)
        if method == "health":
            assert result == Health(True, "native PDF and DOCX")
        else:
            assert isinstance(result, EngineReply) and result.markdown == "converted"
        assert len(launch.launched) == 2 and all(reaped(p) for p in launch.procs)
        assert not parser._children and not parser._running and only_this_task()

    asyncio.run(check())


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("times", [0, 1, 2])
def test_stop_during_creation_waits_for_the_child(
    launch: Launch, method: Method, times: int
) -> None:
    parser = Docling(EngineContext("docling", VERSION))

    async def check() -> None:
        first = read(parser, method)
        await parked(launch)
        queued = [read(parser, method) for _ in range(2)]
        await cancel(first, times)
        stopping = asyncio.create_task(parser.stop())
        await asyncio.sleep(0.2)
        assert not stopping.done(), "stop() returned while a child was being created"
        assert not first.done() and len(parser._running) == 3
        (proc,) = launch.procs
        launch.release()
        await asyncio.wait_for(stopping, 10)
        # stop() returned: the child is reaped, nothing is tracked and no queued read ran.
        assert reaped(proc) and len(launch.launched) == 1
        assert not parser._children and not parser._running
        results = await asyncio.gather(first, *queued, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) for r in results), results
        assert only_this_task()

    asyncio.run(check())


def test_deadlines_during_creation_stay_a_deadline(launch: Launch) -> None:
    parser = Docling(EngineContext("docling", VERSION))
    scope: list[asyncio.Timeout] = []

    async def outer() -> EngineReply:
        async with asyncio.timeout(0.4) as deadline:
            scope.append(deadline)
            return await parser.parse(b"%PDF-1.7", PDF, URL, ParseOpts(timeout_s=0.2))

    async def check() -> None:
        first = asyncio.create_task(outer())
        await parked(launch)
        queued = read(parser, "parse")
        await until(lambda: scope[0].expired())  # the parse deadline fired, then the outer one
        await asyncio.sleep(0.1)
        assert not first.done() and not queued.done() and len(launch.launched) == 1
        (proc,) = launch.procs
        launch.release()
        with pytest.raises(TimeoutError):
            await first
        assert reaped(proc) and first.cancelling() == 0
        result = await asyncio.wait_for(queued, 10)
        assert result.markdown == "converted" and len(launch.launched) == 2
        assert not parser._children and not parser._running and only_this_task()

    asyncio.run(check())


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("times", [0, 2])
def test_failed_launch(launch: Launch, method: Method, times: int) -> None:
    parser = Docling(EngineContext("docling", VERSION))
    launch.refuse = True
    errors: list[dict[str, Any]] = []

    async def check() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        first = read(parser, method)
        await parked(launch)
        await cancel(first, times)
        launch.release()
        if times:
            with pytest.raises(asyncio.CancelledError):
                await first
        elif method == "health":
            assert await first == Health(False, "Docling probe unavailable")
        else:
            reply = await first
            assert reply.status == "blocked" and reply.error == "Docling launch refused"
        assert not parser._running and only_this_task()
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(check())
    gc.collect()
    assert not errors, errors
