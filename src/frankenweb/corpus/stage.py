"""One-shot helpers. Only the verified generation imports the core or its dependencies."""

import asyncio
import os
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager

from .. import hardening, store
from ..paths import resolve
from ..secrets import TokenHolder, read_frame


async def serve(generation: str, listener: socket.socket, channel: socket.socket) -> None:
    import uvicorn
    from starlette.applications import Starlette

    from ..core import Core
    from ..stats import Recorder
    from .probe import case_route

    paths = resolve()
    key = read_frame(channel.fileno())
    if not key:
        raise RuntimeError("missing run key")
    tokens = TokenHolder()
    tokens.set(read_frame(channel.fileno()))
    recorder = Recorder(paths.stats_db, int(os.environ.get("FW_STATS_RETENTION_DAYS", "180")))
    async with AsyncExitStack() as cleanup:
        cleanup.callback(recorder.close)
        cleanup.callback(tokens.set, None)
        core = Core.load(paths, generation, tokens, recorder, staging=True)
        if core.cache:
            cleanup.callback(core.cache.close)
        # The lifespan drains this stack before uvicorn re-raises SIGTERM.
        # Its outer exit also covers startup failure and cancellation.
        cleanup.push_async_callback(core.stop)
        await core.start()

        @asynccontextmanager
        async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
            # Uvicorn re-raises SIGTERM after ASGI shutdown. Drain queued calls
            # here, keeping the outer stack for failures before startup.
            try:
                yield
            finally:
                await cleanup.aclose()
                channel.sendall(b"0")

        app = Starlette(routes=[case_route(core, key)], lifespan=lifespan)
        config = uvicorn.Config(app, access_log=False, log_config=None, ws="none")
        server = uvicorn.Server(config)
        async with asyncio.TaskGroup() as group:
            task = group.create_task(server.serve(sockets=[listener]))
            while not server.started:
                if task.done():
                    raise RuntimeError("staging server did not start")
                await asyncio.sleep(0.01)
            channel.sendall(b"1")


def main() -> None:
    hardening.no_dumps()
    if sys.argv[1] == "sync":
        result = store.sync(resolve(), activate="no", stage_live=sys.argv[2])
        if result.live_problems or result.activated:
            raise RuntimeError("unsafe generation")
        print(result.genid)
        return
    generation, listener, channel = sys.argv[1:]
    with socket.socket(fileno=int(listener)) as sock, socket.socket(fileno=int(channel)) as pipe:
        sock.set_inheritable(False)
        pipe.set_inheritable(False)
        asyncio.run(serve(generation, sock, pipe))


if __name__ == "__main__":
    main()
