"""A cancelled conversion keeps its slot until its child is drained and reaped.

The stub child starts a grandchild that inherits its stdout and then sleeps. After
the child is killed the grandchild keeps the pipe open until the hold file exists,
so the cleanup drain is provably in progress while the test cancels again, stops
the engine or lets an outer deadline expire.
"""

import asyncio
import sys
import tomllib
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import anyio
import pytest

from frankenweb import chains
from frankenweb.engines import docling
from frankenweb.engines.base import EngineContext, EngineReply, ParseOpts
from frankenweb.engines.docling import PDF, Docling
from frankenweb.engines.fakes import FakeFetcher

VERSION = "2.150.1"
URL = "https://example.invalid/file.pdf"
ROOT = Path(__file__).resolve().parents[1]
HOLD = """
import os, sys, time
end = time.monotonic() + 30
while not os.path.exists(sys.argv[1]) and time.monotonic() < end:
    time.sleep(0.01)
"""
CHILD = """
import pathlib, subprocess, sys, time
hold, started = sys.argv[1:3]
sys.stdin.buffer.read()
subprocess.Popen([sys.executable, "-Ic", sys.argv[3], hold], stdin=subprocess.DEVNULL)
pathlib.Path(started).touch()
time.sleep(60)
"""


class Stub:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.hold = tmp / "hold"
        self.launched: list[str] = []

    def command(self, mode: str, _version: str) -> list[str]:
        self.launched.append(mode)
        started = self.tmp / f"started-{len(self.launched)}"
        return [sys.executable, "-Ic", CHILD, str(self.hold), str(started), HOLD]

    def started(self) -> int:
        return len(list(self.tmp.glob("started-*")))

    def release(self) -> None:
        self.hold.touch()


@pytest.fixture
def stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stub]:
    found = Stub(tmp_path)
    monkeypatch.setattr(docling, "_command", found.command)
    monkeypatch.setenv("DOCLING_WORKERS", "1")
    try:
        yield found
    finally:
        found.release()  # never leave a grandchild waiting


def engine() -> Docling:
    return Docling(EngineContext("docling", VERSION))


def parse(parser: Docling, timeout: float = 30) -> asyncio.Task[EngineReply]:
    opts = ParseOpts(timeout_s=timeout)
    return asyncio.create_task(parser.parse(b"%PDF-1.7", PDF, URL, opts))


async def until(check: Callable[[], bool], seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.01)


async def running(parser: Docling, stub: Stub) -> asyncio.subprocess.Process:
    """The one running child, once its grandchild holds the pipe."""
    await until(lambda: len(parser._children) == 1)
    (proc,) = parser._children
    await until(lambda: stub.started() == 1)
    return proc


async def in_drain[T](proc: asyncio.subprocess.Process, task: asyncio.Future[T]) -> None:
    """The child was killed, and the task is still draining its pipe."""
    await until(lambda: proc.returncode is not None)
    await asyncio.sleep(0.1)
    assert not task.done()


def test_second_cancel_keeps_the_slot_until_the_child_is_reaped(stub: Stub) -> None:
    parser = engine()

    async def check() -> None:
        first = parse(parser)
        proc = await running(parser, stub)
        queued = parse(parser)
        first.cancel()
        await in_drain(proc, first)
        first.cancel()  # the second cancellation lands in the cleanup drain
        await asyncio.sleep(0.2)
        assert not first.done() and not queued.done()
        assert stub.launched == ["pdf"], "the queued read took the slot early"
        assert proc in parser._children and len(parser._running) == 2
        stub.release()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert proc not in parser._children
        await until(lambda: stub.launched == ["pdf", "pdf"])
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert not parser._children and not parser._running

    asyncio.run(check())


def test_stop_during_a_second_cancel_waits_for_the_drain(stub: Stub) -> None:
    parser = engine()

    async def check() -> None:
        first = parse(parser)
        proc = await running(parser, stub)
        queued = [parse(parser) for _ in range(2)]
        first.cancel()
        await in_drain(proc, first)
        first.cancel()
        stopping = asyncio.create_task(parser.stop())
        await asyncio.sleep(0.2)
        assert not stopping.done() and not first.done()
        assert proc in parser._children and len(parser._running) == 3
        stub.release()
        await asyncio.wait_for(stopping, 10)
        # stop() returned: nothing is tracked, pending or alive, and no queued read ran.
        assert not parser._children and not parser._running
        assert proc.returncode is not None and stub.launched == ["pdf"]
        results = await asyncio.gather(first, *queued, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) for r in results), results

    asyncio.run(check())


def test_outer_deadline_during_the_drain_stays_a_deadline(stub: Stub) -> None:
    parser = engine()
    scope: list[asyncio.Timeout] = []

    async def read() -> EngineReply:
        async with asyncio.timeout(1.0) as outer:
            scope.append(outer)
            return await parser.parse(b"%PDF-1.7", PDF, URL, ParseOpts(timeout_s=0.3))

    async def check() -> None:
        task = asyncio.create_task(read())
        proc = await running(parser, stub)
        await in_drain(proc, task)  # the inner parse deadline killed the child
        await until(lambda: scope[0].expired())  # the outer one fires in the drain
        assert not task.done() and proc in parser._children
        stub.release()
        with pytest.raises(TimeoutError):
            await task
        assert not parser._children and not parser._running
        # The slot is free again: the next read launches at once.
        stub.hold.unlink()
        late = parse(parser, 0.3)
        await until(lambda: stub.launched == ["pdf", "pdf"])
        stub.release()
        with pytest.raises(TimeoutError):
            await late
        assert not parser._children and not parser._running

    asyncio.run(check())


def test_runner_deadline_during_the_drain(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    parser = engine()
    convert = parser.parse

    async def late(raw: bytes, mime: str, url: str, opts: ParseOpts | None = None) -> EngineReply:
        # The Runner's step deadline fires first and the parser's own one, computed
        # from the same remaining time, fires 0.1 s later inside the cleanup drain.
        await asyncio.sleep(0.1)
        return await convert(raw, mime, url, opts)

    monkeypatch.setattr(parser, "parse", late)
    http = FakeFetcher("scrapling-http", reply=EngineReply("ok", 200, URL, PDF, raw=b"%PDF-1.7"))
    fallback = FakeFetcher("firecrawl-local", reply=EngineReply("ok", 200, URL, PDF, markdown="x"))
    paid = FakeFetcher("remote", reply=EngineReply("ok", 200, URL, PDF, markdown="x"))
    plan = chains.parse(tomllib.loads((ROOT / "chains.toml").read_text()))
    plan.chains["documents"] = chains.Chain("documents", ("docs", "paid"), 0)
    plan.steps["paid"] = chains.Step("paid", (paid.id,))
    slots = {e.id: chains.Slot(e, "free") for e in (parser, http, fallback)}
    slots[paid.id] = chains.Slot(paid, "paid")
    run = chains.Runner(plan, slots, None)

    async def check() -> None:
        task = asyncio.create_task(run.run(URL, 0.5))
        proc = await running(parser, stub)
        await in_drain(proc, task)
        await asyncio.sleep(0.6)  # past the Runner deadline, still draining
        assert not task.done() and proc in parser._children
        stub.release()
        result = await asyncio.wait_for(task, 10)
        assert result.status == "error" and result.credits == 0
        assert result.attempts[-1].reason == "document deadline"
        assert not parser._children and not parser._running
        assert len(http.calls) == 1 and not fallback.calls and not paid.calls
        assert stub.launched == ["pdf"]

    asyncio.run(check())


type Method = Literal["parse", "health"]


async def call(parser: Docling, method: Method) -> Any:
    if method == "health":
        return await parser.health()
    return await parser.parse(b"%PDF-1.7", PDF, URL, ParseOpts(timeout_s=30))


def reasons(exc: BaseException | None) -> list[tuple[Any, ...]]:
    """The arguments of each cancellation in the chain, latest first."""
    found = []
    while isinstance(exc, asyncio.CancelledError):
        found.append(exc.args)
        exc = exc.__context__
    return found


@pytest.mark.parametrize("method", ["parse", "health"])
def test_cancel_during_the_drain_keeps_its_reason(stub: Stub, method: Method) -> None:
    parser = engine()

    async def check() -> None:
        try:
            first = asyncio.create_task(call(parser, method))
            proc = await running(parser, stub)
            first.cancel("request cancelled 1")
            await in_drain(proc, first)
            first.cancel("request cancelled 2")  # lands in the cleanup drain
            await asyncio.sleep(0.2)
            assert not first.done() and proc in parser._children
            stub.release()
            with pytest.raises(asyncio.CancelledError) as raised:
                await first
            assert reasons(raised.value)[:2] == [
                ("request cancelled 2",),
                ("request cancelled 1",),
            ]
            assert not parser._children and not parser._running
        finally:
            stub.release()
            await parser.stop()

    asyncio.run(check())


@pytest.mark.parametrize("method", ["parse", "health"])
def test_incomparable_reasons_during_the_drain_keep_the_child(stub: Stub, method: Method) -> None:
    """Comparing these two reasons raises, so the drain must not compare them."""
    parser = engine()
    payloads = Decimal(1), Decimal("sNaN")

    async def check() -> None:
        try:
            first = asyncio.create_task(call(parser, method))
            proc = await running(parser, stub)
            first.cancel("request cancelled")
            await in_drain(proc, first)
            for payload in payloads:
                first.cancel(payload)  # lands in the cleanup drain
                await asyncio.sleep(0)
            stopping = asyncio.create_task(parser.stop())
            await asyncio.sleep(0.2)
            assert not first.done() and not stopping.done() and proc in parser._children
            stub.release()
            await asyncio.wait_for(stopping, 10)
            assert not parser._children and not parser._running
            with pytest.raises(asyncio.CancelledError) as raised:
                await first
            assert len(raised.value.args) == 1 and raised.value.args[0] is payloads[-1]
        finally:
            stub.release()
            await parser.stop()

    asyncio.run(check())


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("kind", ["cancel_scope", "fail_after"])
def test_anyio_scope_during_the_drain_keeps_its_meaning(
    stub: Stub, method: Method, kind: str
) -> None:
    parser = engine()
    scopes: list[anyio.CancelScope] = []

    async def scoped() -> bool:
        with anyio.fail_after(0.5) if kind == "fail_after" else anyio.CancelScope() as scope:
            scopes.append(scope)
            await call(parser, method)
        return scope.cancelled_caught

    async def check() -> None:
        try:
            first = asyncio.create_task(scoped())
            proc = await running(parser, stub)
            if kind == "cancel_scope":
                scopes[0].cancel()
            await in_drain(proc, first)  # the scope killed the child and cancels again
            await asyncio.sleep(0.2)
            assert not first.done() and proc in parser._children
            stub.release()
            if kind == "fail_after":
                with pytest.raises(TimeoutError):
                    await first
            else:
                assert await first, "the scope did not recognise its own cancellation"
            assert first.cancelling() == 0
            assert not parser._children and not parser._running
        finally:
            stub.release()
            await parser.stop()

    asyncio.run(check())
