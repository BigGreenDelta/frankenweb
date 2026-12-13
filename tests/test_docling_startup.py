"""A read cancelled while its child is still being created keeps its gate.

The launch is wrapped so that it parks after the fork until the test opens the
gate. Like CPython, the wrapper reacts to a cancellation by closing the half-started
child and waiting for it under one shield; here that wait lasts until the hold
event is set. A second cancellation then interrupts the shielded wait. The engine
must still hold its slot or probe lock and keep stop() waiting until the child is
reaped, for conversions and readiness probes alike. The caller's own cancellation,
with its reason, comes out once the child is reaped, so asyncio and AnyIO deadlines
and scopes keep their meaning.

Every check opens the gates when it ends, so a failed assertion surfaces instead
of leaving a cancelled launch waiting for a release that never comes.
"""

import asyncio
import gc
import os
import sys
from collections.abc import Callable, Coroutine, Iterator
from decimal import Decimal
from typing import Any, Literal

import anyio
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


def run(launch: Launch, check: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Run the check, then always open the gates and finish every other task."""

    async def main() -> None:
        try:
            await check()
        finally:
            launch.release()
            others = asyncio.all_tasks() - {asyncio.current_task()}
            for task in others:
                task.cancel()
            await asyncio.gather(*others, return_exceptions=True)

    asyncio.run(main())


async def call(parser: Docling, method: Method, timeout: float = 30) -> Any:
    if method == "health":
        return await parser.health()
    return await parser.parse(b"%PDF-1.7", PDF, URL, ParseOpts(timeout_s=timeout))


def read(parser: Docling, method: Method, timeout: float = 30) -> asyncio.Task[Any]:
    return asyncio.create_task(call(parser, method, timeout))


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


async def cancel(task: asyncio.Task[Any], times: int, reason: str | None = None) -> None:
    for i in range(times):
        task.cancel(reason and f"{reason} {i + 1}")
        await asyncio.sleep(0)  # the next one lands in the cleanup of the previous one


def reasons(exc: BaseException | None) -> list[tuple[Any, ...]]:
    """The arguments of each cancellation in the chain, latest first."""
    found = []
    while isinstance(exc, asyncio.CancelledError):
        found.append(exc.args)
        exc = exc.__context__
    return found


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

    run(launch, check)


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

    run(launch, check)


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

    run(launch, check)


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
        await cancel(first, times, "request cancelled")
        launch.release()
        if times:
            with pytest.raises(asyncio.CancelledError) as raised:
                await first
            assert reasons(raised.value)[:2] == [
                ("request cancelled 2",),
                ("request cancelled 1",),
            ]
        elif method == "health":
            assert await first == Health(False, "Docling probe unavailable")
        else:
            reply = await first
            assert reply.status == "blocked" and reply.error == "Docling launch refused"
        assert not parser._running and only_this_task()
        gc.collect()
        await asyncio.sleep(0)

    run(launch, check)
    gc.collect()
    assert not errors, errors


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("times", [1, 2])
def test_cancel_during_creation_keeps_its_reason(
    launch: Launch, method: Method, times: int
) -> None:
    parser = Docling(EngineContext("docling", VERSION))

    async def check() -> None:
        first = read(parser, method)
        await parked(launch)
        queued = read(parser, method)
        await cancel(first, times, "request cancelled")
        await asyncio.sleep(0.2)
        assert not first.done() and len(launch.launched) == 1
        (proc,) = launch.procs
        launch.release()
        with pytest.raises(asyncio.CancelledError) as raised:
            await first
        assert reaped(proc)
        # The latest reason comes out, chained to the earlier one.
        expected = [(f"request cancelled {i}",) for i in range(times, 0, -1)]
        assert reasons(raised.value)[:times] == expected
        await asyncio.wait_for(queued, 10)
        assert len(launch.launched) == 2 and only_this_task()

    run(launch, check)


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("kind", ["cancel_scope", "fail_after"])
def test_anyio_scope_during_creation_keeps_its_meaning(
    launch: Launch, method: Method, kind: str
) -> None:
    parser = Docling(EngineContext("docling", VERSION))
    scopes: list[anyio.CancelScope] = []

    async def scoped() -> bool:
        with anyio.fail_after(0.1) if kind == "fail_after" else anyio.CancelScope() as scope:
            scopes.append(scope)
            await call(parser, method)
        return scope.cancelled_caught

    async def check() -> None:
        first = asyncio.create_task(scoped())
        await parked(launch)
        queued = read(parser, method)
        if kind == "cancel_scope":
            scopes[0].cancel()
        await until(lambda: scopes[0].cancel_called)
        await asyncio.sleep(0.2)  # the scope cancels again on every loop turn
        assert not first.done() and len(launch.launched) == 1
        (proc,) = launch.procs
        launch.release()
        if kind == "fail_after":
            with pytest.raises(TimeoutError):
                await first
        else:
            assert await first, "the scope did not recognise its own cancellation"
        assert reaped(proc) and first.cancelling() == 0
        await asyncio.wait_for(queued, 10)
        assert len(launch.launched) == 2 and only_this_task()

    run(launch, check)


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("times", [1, 2])
def test_cancelled_read_leaves_no_reference_cycle(
    launch: Launch, method: Method, times: int
) -> None:
    """A stored cancellation whose traceback ties it to a frame that still holds it
    keeps that frame, the document bytes and the child alive until cyclic gc."""
    parser = Docling(EngineContext("docling", VERSION))
    found: list[int] = []

    async def check() -> None:
        for _ in range(3):
            launch.gate.clear()
            launch.hold.clear()
            launch.parked = 0
            first = read(parser, method)
            await parked(launch)
            await cancel(first, times, "request cancelled")
            launch.release()
            await asyncio.wait({first})
            assert first.cancelled()
            del first
        found.append(gc.collect())

    gc.collect()
    gc.disable()
    try:
        run(launch, check)
    finally:
        gc.enable()
    assert found == [0], "cancelled reads left cyclic garbage"


class Opaque:
    """A cancellation payload whose comparison, hashing and formatting all fail."""

    def __eq__(self, other: object) -> bool:
        raise AssertionError("compared an opaque cancellation payload")

    def __ne__(self, other: object) -> bool:
        raise AssertionError("compared an opaque cancellation payload")

    def __hash__(self) -> int:
        raise AssertionError("hashed an opaque cancellation payload")

    def __repr__(self) -> str:
        raise AssertionError("formatted an opaque cancellation payload")

    def __bool__(self) -> bool:
        raise AssertionError("tested an opaque cancellation payload")


DELIVERIES: dict[str, Callable[[], tuple[object, ...]]] = {
    "opaque": lambda: (Opaque(), Opaque()),
    "decimal": lambda: (Decimal(1), Decimal("sNaN")),  # comparing them raises
    "recurring": lambda: ("a", "b", "a"),
}


def carries(exc: BaseException | None, payload: object) -> bool:
    return isinstance(exc, asyncio.CancelledError) and (
        len(exc.args) == 1 and exc.args[0] is payload
    )


@pytest.mark.parametrize("method", ["parse", "health"])
@pytest.mark.parametrize("kind", sorted(DELIVERIES))
def test_cancel_reasons_during_creation_run_no_caller_code(
    launch: Launch, method: Method, kind: str
) -> None:
    """Reasons are told apart without comparing payloads, and a reason that comes
    back is the latest one, so stop() still waits for the child."""
    parser = Docling(EngineContext("docling", VERSION))
    payloads = DELIVERIES[kind]()

    async def check() -> None:
        first = read(parser, method)
        await parked(launch)
        for payload in payloads:
            first.cancel(payload)
            await asyncio.sleep(0)  # each one arrives on its own loop turn
        stopping = asyncio.create_task(parser.stop())
        await asyncio.sleep(0.2)
        (proc,) = launch.procs
        assert not first.done() and not stopping.done()
        assert len(parser._running) == 1 and not reaped(proc)
        launch.release()
        await asyncio.wait_for(stopping, 10)
        assert reaped(proc) and not parser._children and not parser._running
        with pytest.raises(asyncio.CancelledError) as raised:
            await first
        top = raised.value
        assert carries(top, payloads[-1]) and carries(top.__context__, payloads[-2])
        assert top.__context__ is not None
        assert not isinstance(top.__context__.__context__, asyncio.CancelledError)
        assert only_this_task()

    run(launch, check)


def test_settle_keeps_one_link_per_reason() -> None:
    """A reason that arrives again replaces its earlier arrival, so storage stays
    bounded by the distinct reasons and their order follows the latest arrivals."""
    found: list[int] = []

    async def main() -> None:
        pending = asyncio.get_running_loop().create_future()
        waiter = asyncio.create_task(docling._settle(pending))
        await asyncio.sleep(0)
        # Equal strings, each a new object, as an AnyIO scope might send them.
        scopes = ["".join(["scope ", str(i % 2)]) for i in range(100)]
        opaque = Opaque()
        for reason in [*scopes, opaque, scopes[0]]:
            waiter.cancel(reason)
            await asyncio.sleep(0)
        pending.set_result(None)
        top = await waiter
        assert top is not None and carries(top, scopes[0])
        middle = top.__context__
        assert middle is not None and carries(middle, opaque)
        bottom = middle.__context__
        assert bottom is not None and carries(bottom, scopes[-1]) and bottom.__context__ is None
        del top, middle, bottom
        found.append(gc.collect())

        with anyio.CancelScope() as scope:
            scope.cancel()
            pending = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_later(0.1, pending.set_result, None)
            got = await docling._settle(pending)  # the scope cancels on every loop turn
            assert got is not None and got.__context__ is None
            raise got
        assert scope.cancelled_caught

    gc.collect()
    gc.disable()
    try:
        asyncio.run(main())
    finally:
        gc.enable()
    assert found == [0], "settling left cyclic garbage"


@pytest.mark.parametrize("method", ["parse", "health"])
def test_launch_task_names_its_loop(
    launch: Launch, monkeypatch: pytest.MonkeyPatch, method: Method
) -> None:
    """The launch task is built on the running loop, which it names, and starts eagerly.

    CPython 3.14.4 fails an eager Task built without its loop, while 3.14.10 finds
    the running loop. The stand-in fails the same way on every interpreter, so the
    check does not depend on which release runs it.
    """
    made: list[tuple[asyncio.AbstractEventLoop | None, bool]] = []

    class Strict(asyncio.Task[Any]):
        def __init__(
            self,
            coro: Coroutine[Any, Any, Any],
            *,
            loop: asyncio.AbstractEventLoop | None = None,
            eager_start: bool = False,
            **kwargs: Any,
        ) -> None:
            made.append((loop, eager_start))
            if eager_start and loop is None:
                coro.close()
                raise AttributeError("'NoneType' object has no attribute 'is_running'")
            super().__init__(coro, loop=loop, eager_start=eager_start, **kwargs)

    monkeypatch.setattr(asyncio, "Task", Strict)
    parser = Docling(EngineContext("docling", VERSION))

    async def check() -> None:
        launch.release()
        if method == "health":
            assert await call(parser, method) == Health(True, "native PDF and DOCX")
        else:
            reply = await call(parser, method)
            assert reply.status == "ok" and reply.markdown == "converted"
        assert made == [(asyncio.get_running_loop(), True)]
        assert launch.launched == ["check" if method == "health" else "pdf"]
        assert not parser._running and not parser._children and only_this_task()

    run(launch, check)


def test_settle_leaves_a_late_failure_to_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task that fails after the caller is cancelled reports nothing to the loop.

    CPython 3.14.4 hands the exception of a shielded future to the loop's exception
    handler once the shield is cancelled, though the caller reads it later. The
    stand-in shield does the same on every interpreter.
    """
    real = asyncio.shield

    def report(inner: asyncio.Future[Any]) -> None:
        if not inner.cancelled() and (exc := inner.exception()) is not None:
            context = {"message": "exception in shielded future", "exception": exc}
            inner.get_loop().call_exception_handler(context)

    def shield(inner: asyncio.Future[Any]) -> asyncio.Future[Any]:
        outer = real(inner)
        outer.add_done_callback(lambda done: done.cancelled() and inner.add_done_callback(report))
        return outer

    monkeypatch.setattr(asyncio, "shield", shield)
    errors: list[dict[str, Any]] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        pending = loop.create_future()
        waiter = asyncio.create_task(docling._settle(pending))
        await asyncio.sleep(0)
        waiter.cancel("request cancelled")
        await asyncio.sleep(0)
        pending.set_exception(OSError("launch refused"))
        got = await waiter
        assert got is not None and got.args == ("request cancelled",)
        assert isinstance(pending.exception(), OSError)
        del got
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(main())
    gc.collect()
    assert not errors, errors


def test_settle_marks_a_late_failure_read() -> None:
    """A task that fails after the caller is cancelled leaves no unread exception.

    The caller raises its own cancellation and may never read the task, as the
    reaper does with its drain. A shield of the task marked the exception read;
    settling must do the same.
    """
    errors: list[dict[str, Any]] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, ctx: errors.append(ctx))

        async def fail() -> None:
            await asyncio.sleep(0.01)
            raise OSError("drain failed")

        task = asyncio.ensure_future(fail())
        waiter = asyncio.create_task(docling._settle(task))
        await asyncio.sleep(0)
        waiter.cancel("request cancelled")
        got = await waiter
        assert got is not None and got.args == ("request cancelled",)
        del got, task, waiter
        gc.collect()
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(main())
    gc.collect()
    assert not errors, errors
