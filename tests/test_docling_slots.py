"""Conversions share a bounded pool and the readiness probe has a slot of its own."""

import asyncio
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from frankenweb import chains
from frankenweb.engines import docling
from frankenweb.engines.base import EngineContext, EngineReply, ParseOpts
from frankenweb.engines.docling import PDF, Docling
from frankenweb.engines.fakes import FakeDocParser, FakeFetcher

VERSION = "2.150.1"
URL = "https://example.invalid/file.pdf"
# A conversion waits until the gate file exists. The probe answers at once, or as a
# child whose PDF or DOCX pipeline failed to initialise (status 4, nothing written).
CHILD = """
import os, sys, time
mode, gate, probe = sys.argv[1:4]
if mode == "check":
    if probe == "ready":
        sys.stdout.write("ready")
    sys.exit(0 if probe == "ready" else 4)
while not os.path.exists(gate):
    time.sleep(0.01)
sys.stdout.write("converted " + mode)
"""


class Peak(set[asyncio.subprocess.Process]):
    """The children set, remembering how many were alive at once."""

    peak = 0

    def add(self, item: asyncio.subprocess.Process) -> None:
        super().add(item)
        self.peak = max(self.peak, len(self))


class Stub:
    def __init__(self, tmp: Path) -> None:
        self.gate = tmp / "go"
        self.probe = "ready"
        self.launched: list[str] = []

    def command(self, mode: str, _version: str) -> list[str]:
        self.launched.append(mode)
        return [sys.executable, "-Ic", CHILD, mode, str(self.gate), self.probe]

    def release(self) -> None:
        self.gate.touch()


@pytest.fixture
def stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stub]:
    found = Stub(tmp_path)
    monkeypatch.setattr(docling, "_command", found.command)
    yield found


def engine(monkeypatch: pytest.MonkeyPatch, workers: int) -> Docling:
    monkeypatch.setenv("DOCLING_WORKERS", str(workers))
    parser = Docling(EngineContext("docling", VERSION))
    parser._children = Peak()
    return parser


def peak(parser: Docling) -> int:
    children = parser._children
    assert isinstance(children, Peak)
    return children.peak


async def alive(parser: Docling, count: int) -> None:
    async with asyncio.timeout(10):
        while len(parser._children) < count:
            await asyncio.sleep(0.01)


def parse(parser: Docling, timeout: float = 30) -> asyncio.Task[EngineReply]:
    opts = ParseOpts(timeout_s=timeout)
    return asyncio.create_task(parser.parse(b"%PDF-1.7", PDF, URL, opts))


@pytest.mark.parametrize("cpus", [1, 4, 8, 16, 32, 128, 512])
@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        (None, 1),
        ("", 1),
        ("  ", 1),
        ("0", 1),
        ("-3", 1),
        ("many", 1),
        ("2.5", 1),
        ("1", 1),
        (" 3 ", 3),
        ("3", 3),
        ("16", 16),
        ("99", docling.MAX_WORKERS),
    ],
)
def test_worker_count(
    monkeypatch: pytest.MonkeyPatch, cpus: int, setting: str | None, expected: int
) -> None:
    # One conversion unless explicitly raised: the CPU count never adds slots.
    monkeypatch.setattr(docling.os, "process_cpu_count", lambda: cpus)
    monkeypatch.setattr(docling.os, "cpu_count", lambda: cpus)
    env = {} if setting is None else {"DOCLING_WORKERS": setting}
    assert docling.workers(env) == expected
    monkeypatch.delenv("DOCLING_WORKERS", raising=False)
    if setting is not None:
        monkeypatch.setenv("DOCLING_WORKERS", setting)
    assert Docling(EngineContext("docling", VERSION)).parallel == expected


@pytest.mark.parametrize("reads", [3, 6])
def test_conversions_overlap_up_to_the_cap(
    stub: Stub, monkeypatch: pytest.MonkeyPatch, reads: int
) -> None:
    parser = engine(monkeypatch, 3)

    async def check() -> None:
        tasks = [parse(parser) for _ in range(reads)]
        await alive(parser, 3)
        await asyncio.sleep(0.3)
        assert len(parser._children) == 3 and stub.launched.count("pdf") == 3
        # A fresh probe runs beside the conversions and does not take a slot.
        assert (await asyncio.wait_for(parser.health(), 5)).ok
        assert stub.launched.count("check") == 1 and peak(parser) == 4
        stub.release()
        replies = await asyncio.gather(*tasks)
        assert [r.status for r in replies] == ["ok"] * reads
        assert stub.launched.count("pdf") == reads and peak(parser) == 4
        assert not parser._children and not parser._running

    asyncio.run(check())


@pytest.mark.parametrize("pipeline", ["pdf", "docx"])
def test_failed_pipeline_is_reported_during_a_conversion(
    stub: Stub, monkeypatch: pytest.MonkeyPatch, pipeline: str
) -> None:
    parser = engine(monkeypatch, 1)

    async def check() -> None:
        task = parse(parser)
        await alive(parser, 1)
        assert (await asyncio.wait_for(parser.health(), 5)).ok
        stub.probe = pipeline + " pipeline failed"
        health = await asyncio.wait_for(parser.health(), 5)
        assert not health.ok and health.detail == "Docling unavailable"
        assert task.done() is False and stub.launched.count("check") == 2
        stub.release()
        assert (await task).status == "ok"
        # A successful conversion does not make the failed probe healthy again.
        assert not (await parser.health()).ok
        stub.probe = "ready"
        assert (await parser.health()).ok

    asyncio.run(check())


def test_probes_never_take_more_than_one_slot(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    parser = engine(monkeypatch, 2)
    monkeypatch.setattr(
        docling,
        "_command",
        lambda mode, _v: [sys.executable, "-Ic", "import time; time.sleep(0.3); print('x')"],
    )

    async def check() -> None:
        results = await asyncio.gather(*(parser.health() for _ in range(4)))
        assert not any(h.ok for h in results) and peak(parser) == 1

    asyncio.run(check())


def test_queued_read_keeps_its_deadline(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    parser = engine(monkeypatch, 1)

    async def check() -> None:
        first = parse(parser)
        await alive(parser, 1)
        with pytest.raises(TimeoutError):
            await parser.parse(b"%PDF-1.7", PDF, URL, ParseOpts(timeout_s=0.2))
        assert stub.launched == ["pdf"] and len(parser._running) == 1
        stub.release()
        assert (await first).status == "ok"

    asyncio.run(check())


@pytest.mark.parametrize("phase", ["queued", "running"])
def test_cancellation(stub: Stub, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    parser = engine(monkeypatch, 1)

    async def check() -> None:
        first = parse(parser)
        await alive(parser, 1)
        (running,) = parser._children
        second = parse(parser)
        await asyncio.sleep(0.1)
        target = second if phase == "queued" else first
        target.cancel()
        with pytest.raises(asyncio.CancelledError):
            await target
        if phase == "running":
            assert running.returncode is not None
            await alive(parser, 1)
            assert stub.launched == ["pdf", "pdf"]
        else:
            assert stub.launched == ["pdf"] and running.returncode is None
        stub.release()
        assert (await (second if phase == "running" else first)).status == "ok"
        assert not parser._children and not parser._running

    asyncio.run(check())


@pytest.mark.parametrize("exit_mode", ["stop", "timeout"])
def test_every_child_is_reaped(stub: Stub, monkeypatch: pytest.MonkeyPatch, exit_mode: str) -> None:
    parser = engine(monkeypatch, 2)

    async def check() -> None:
        async with asyncio.timeout(10):
            tasks = [parse(parser, 0.5 if exit_mode == "timeout" else 30) for _ in range(3)]
            probe = asyncio.create_task(parser.health())
            await alive(parser, 2)
            procs = list(parser._children)
            if exit_mode == "stop":
                await parser.stop()
                # stop() returns only once every child is reaped and every call ended.
                assert all(p.returncode is not None for p in procs)
                assert not parser._children and not parser._running
            results = await asyncio.gather(*tasks, return_exceptions=True)
            expected = asyncio.CancelledError if exit_mode == "stop" else TimeoutError
            assert all(isinstance(r, expected) for r in results), results
            assert all(p.returncode is not None for p in procs)
            # As before, a stop also ends an in-flight probe by cancellation.
            await asyncio.gather(probe, return_exceptions=True)
            assert not parser._children and not parser._running
            if exit_mode == "stop":
                assert stub.launched.count("pdf") == 2

    asyncio.run(check())


def test_runner_reads_overlap_and_a_queue_timeout_stays_local(
    stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tomllib

    http = FakeFetcher("scrapling-http", reply=EngineReply("ok", 200, URL, PDF, raw=b"%PDF-1.7"))
    fallback = FakeFetcher("firecrawl-local", reply=EngineReply("ok", 200, URL, PDF, markdown="x"))
    unused = FakeDocParser("docling")
    root = Path(__file__).parents[1]
    plan = chains.parse(tomllib.loads((root / "chains.toml").read_text()))
    slots = {e.id: chains.Slot(e, "free") for e in (http, unused, fallback)}
    runner = chains.Runner(plan, slots, None)
    parser = engine(monkeypatch, 2)
    runner.engines[parser.id] = chains.Slot(parser, "free")
    remote = FakeFetcher("remote", reply=EngineReply("ok", 200, URL, PDF, markdown="paid"))
    runner.chains.chains["documents"] = chains.Chain("documents", ("docs", "paid"), 0)
    runner.chains.steps["paid"] = chains.Step("paid", (remote.id,))
    runner.engines[remote.id] = chains.Slot(remote, "paid")

    async def check() -> None:
        reads = [asyncio.create_task(runner.run(URL, 30)) for _ in range(2)]
        await alive(parser, 2)
        late = await runner.run(URL, 0.5)
        assert late.status == "error" and stub.launched == ["pdf", "pdf"]
        stub.release()
        results = await asyncio.gather(*reads)
        assert [r.status for r in results] == ["ok", "ok"]
        assert all(r.engine_id == parser.id for r in results)
        assert http.calls == [URL] * 3 and not fallback.calls and not unused.calls
        assert not remote.calls and all(r.credits == 0 for r in [*results, late])
        assert all(
            a.engine not in (fallback.id, remote.id) and a.step != "paid"
            for r in [*results, late]
            for a in r.attempts
        )

    asyncio.run(check())
