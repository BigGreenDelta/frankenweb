"""Only a local conversion failure permits a second reader."""

import asyncio
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from frankenweb import chains
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeDocParser, FakeFetcher

URL = "https://example.invalid/file.pdf"
PDF = EngineReply("ok", 200, URL, "application/pdf", raw=b"%PDF-1.7 sample")
ROOT = Path(__file__).parents[1]
type Readers = tuple[chains.Runner, FakeFetcher, FakeDocParser, FakeFetcher]


@pytest.fixture
def readers() -> Readers:
    http = FakeFetcher("scrapling-http", reply=PDF)
    primary = FakeDocParser("docling", markdown="Primary text")
    fallback = FakeFetcher(
        "firecrawl-local",
        reply=EngineReply("ok", 200, URL, "application/pdf", markdown="Local text"),
    )
    plan = chains.parse(tomllib.loads((ROOT / "chains.toml").read_text()))
    assert plan.steps["docs"].engines == (primary.id, fallback.id)
    slots = {e.id: chains.Slot(e, "free") for e in (http, primary, fallback)}
    return chains.Runner(plan, slots, None), http, primary, fallback


def test_primary_first_even_after_a_failed_probe(readers: Readers) -> None:
    runner, http, primary, fallback = readers
    runner.health[primary.id] = {"ok": False}
    result = asyncio.run(runner.run(URL, opts=chains.RequestOpts(ocr=True)))
    assert result.status == "ok" and result.engine_id == primary.id
    assert primary.opts[0] and primary.opts[0].ocr
    assert not fallback.calls and http.calls == [URL]


@pytest.mark.parametrize("status", ["failed", "empty", "exception"])
def test_one_free_fallback(readers: Readers, status: str) -> None:
    runner, http, primary, fallback = readers
    parser = AsyncMock(return_value=EngineReply("ok" if status == "empty" else "failed", None, URL))
    if status == "exception":
        parser.side_effect = ValueError
    primary.parse = parser
    result = asyncio.run(runner.run(URL, 5))
    parser.assert_awaited_once()
    assert result.status == "ok" and result.engine_id == fallback.id
    assert result.cost_class == "free" and result.credits == 0
    assert http.calls == fallback.calls == [URL]
    assert parser.await_args is not None
    assert 0 < fallback.opts[0].timeout_s < parser.await_args.args[-1].timeout_s <= 5


@pytest.mark.parametrize(
    "answer",
    [
        EngineReply("blocked", 403, URL),
        EngineReply("failed", 429, URL),
        EngineReply("not_found", 404, URL),
        EngineReply("too_large", 200, URL),
        EngineReply("failed", None, URL),
        EngineReply("ok", 206, URL, raw=b"%PDF-partial"),
        EngineReply("ok", 200, URL, raw=b"<html>Access denied</html>"),
    ],
)
def test_failed_download_stops_both_readers(readers: Readers, answer: EngineReply) -> None:
    runner, http, primary, fallback = readers
    http.reply = answer
    result = asyncio.run(runner.run(URL))
    assert result.status in {"blocked", "error"} and not primary.calls and not fallback.calls


@pytest.mark.parametrize(
    "failure",
    [
        PermissionError(),
        TimeoutError(),
        EngineReply("blocked", None, URL),
        EngineReply("failed", 403, URL),
        EngineReply("not_found", 410, URL),
        EngineReply("too_large", None, URL),
    ],
)
def test_terminal_failure_never_retries(readers: Readers, failure: Exception | EngineReply) -> None:
    runner, _, primary, fallback = readers
    primary.parse = (
        AsyncMock(side_effect=failure)
        if isinstance(failure, Exception)
        else AsyncMock(return_value=failure)
    )
    result = asyncio.run(runner.run(URL))
    assert result.status in {"blocked", "error"} and not fallback.calls


@pytest.mark.parametrize("phase", ["bytes", "parser", "cancel"])
def test_common_deadline_and_cancellation(readers: Readers, phase: str) -> None:
    runner, http, primary, fallback = readers
    started = asyncio.Event()

    async def stall(*args: object) -> EngineReply:
        started.set()
        await asyncio.sleep(30)
        return PDF

    if phase == "bytes":
        http.fetch = AsyncMock(side_effect=stall)
    else:
        primary.parse = AsyncMock(side_effect=stall)

    async def check() -> None:
        async with asyncio.timeout(2):
            task = asyncio.create_task(runner.run(URL, 1 if phase == "cancel" else 0.05))
            await started.wait()
            if phase == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert (await task).status == "error"
            assert not fallback.calls

    asyncio.run(check())


def test_no_session_or_paid_replay(readers: Readers) -> None:
    runner, _, primary, fallback = readers
    primary.markdown = ""
    result = asyncio.run(runner.run(URL, opts=chains.RequestOpts(session="fixture")))
    assert result.status == "error" and not fallback.calls
    runner.engines[fallback.id] = chains.Slot(fallback, "paid")
    result = asyncio.run(runner.run(URL))
    assert result.status == "error" and not fallback.calls and result.credits == 0


def test_unavailable_parsers_do_not_enable_paid_step(readers: Readers) -> None:
    runner, _, primary, fallback = readers
    del runner.engines[primary.id], runner.engines[fallback.id]
    remote = FakeFetcher("remote")
    runner.chains.chains["documents"] = chains.Chain("documents", ("docs", "paid"), 0)
    runner.chains.steps["paid"] = chains.Step("paid", (remote.id,))
    runner.engines[remote.id] = chains.Slot(remote, "paid")
    result = asyncio.run(runner.run(URL))
    assert result.status == "error" and not remote.calls
    assert all(a.step != "paid" for a in result.attempts)
