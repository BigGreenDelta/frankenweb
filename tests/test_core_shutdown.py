"""Exercise both production teardown paths without binding a server."""

import asyncio
import socket
from unittest.mock import AsyncMock, Mock

import pytest
import uvicorn
from starlette.applications import Starlette

from frankenweb import core, stats
from frankenweb.corpus import stage
from frankenweb.paths import Paths
from frankenweb.secrets import TokenHolder, frame


@pytest.mark.parametrize("staging", [False, True])
@pytest.mark.parametrize("outcome", ["normal", "error", "cancel"])
def test_shutdown_once(
    paths: Paths, monkeypatch: pytest.MonkeyPatch, staging: bool, outcome: str
) -> None:
    events: list[str] = []
    started = asyncio.Event()
    ready = asyncio.Event()
    first, second = AsyncMock(), AsyncMock()
    reader = core.Core(paths, "sample", TokenHolder(), None, fetchers=[first, second])
    stop = AsyncMock(wraps=reader.stop)
    recorder = Mock()
    recorder.close.side_effect = lambda: events.append("recorder")
    monkeypatch.delenv("FW_TOKEN_FD", raising=False)
    monkeypatch.setattr(stage, "resolve", lambda: paths)
    monkeypatch.setattr(stats if staging else core, "Recorder", Mock(return_value=recorder))
    monkeypatch.setattr(core.Core, "load", Mock(return_value=reader))
    monkeypatch.setattr(reader, "stop", stop)

    async def start_second() -> None:
        started.set()
        if outcome == "error":
            raise RuntimeError("second engine")
        if outcome == "cancel":
            await asyncio.Event().wait()

    first.stop.side_effect = lambda: events.append("first")
    second.stop.side_effect = lambda: events.append("second")
    second.start.side_effect = start_second

    async def background(name: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            events.append(name)

    monkeypatch.setattr(reader, "health_loop", lambda: background("health"))
    monkeypatch.setattr(reader, "sweep_loop", lambda: background("sweep"))

    async def serve(server: uvicorn.Server, sockets: list[socket.socket] | None = None) -> None:
        if sockets:
            app = server.config.app
            assert isinstance(app, Starlette)
            async with app.router.lifespan_context(app):
                server.started = True
                await ready.wait()

    monkeypatch.setattr(uvicorn.Server, "serve", serve)

    async def check() -> None:
        parent, child = socket.socketpair()
        with parent, child:
            parent.setblocking(False)
            parent.sendall(frame(b"fixture") + frame(b"") + frame(bytes(32)))
            with socket.socket() as listener:
                run = (
                    stage.serve(reader.generation, listener, child)
                    if staging
                    else core.serve(paths, "127.0.0.1", 0, reader.generation)
                )
                task = asyncio.create_task(run)
                if outcome == "cancel":
                    await started.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif outcome == "error":
                    with pytest.raises(RuntimeError, match="second engine"):
                        await task
                else:
                    if staging:
                        assert await asyncio.get_running_loop().sock_recv(parent, 1) == b"1"
                        ready.set()
                    await task
                    if staging:
                        assert parent.recv(1) == b"0"
        stop.assert_awaited_once()
        assert events[-3:] == ["second", "first", "recorder"]
        expected = ["health", "sweep"] if not staging and outcome == "normal" else []
        assert sorted(events[:-3]) == expected

    asyncio.run(asyncio.wait_for(check(), timeout=5))
