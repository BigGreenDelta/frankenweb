"""Own one optional Firecrawl Local process for the lifetime of the core."""

import asyncio
import os
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

from . import supervisor
from .engines.base import EngineContext, EngineReply, FetchOpts, Health
from .engines.firecrawl_local import FirecrawlLocal
from .kinds import cargo
from .util import tree_sha256
from .workers.client import drop_argv

START_TIMEOUT_S = 5.0


def _candidate_port() -> int:
    # The CLI requires a number. Only the child's bind confirms ownership.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _QuietServer(supervisor.Managed):
    def _launch(self) -> subprocess.Popen:
        # Server diagnostics can contain URLs. Never inherit the core's streams.
        argv = self.make_argv()
        proc = supervisor.spawn(
            argv,
            self.make_env(),
            cwd="/",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        # The pinned server reports the configured address (even for port zero)
        # only after bind succeeds. Keep draining diagnostics without logging them.
        self.bound = threading.Event()
        port = argv[argv.index("--port") + 1]
        marker = f"firecrawl-local listening on http://127.0.0.1:{port}\n".encode()
        assert proc.stderr is not None
        stream, bound = proc.stderr, self.bound

        def drain() -> None:
            with stream:
                while line := stream.readline(4096):
                    if line == marker:
                        bound.set()

        threading.Thread(target=drain, daemon=True).start()
        return proc


class DocumentServer:
    id = cargo.NAME
    version = cargo.VERSION
    caps = FirecrawlLocal.caps

    def __init__(self, directory: Path, tree: str) -> None:
        self.directory = directory
        self.tree = tree
        self.client: FirecrawlLocal | None = None
        self.child = _QuietServer(
            self.id, self._argv, dict, health=self._probe, start_timeout_s=START_TIMEOUT_S
        )

    def _argv(self) -> list[str]:
        if "FIRECRAWL_API_KEY" in os.environ:
            raise OSError("cloud key present")
        if self.directory.is_symlink() or tree_sha256(self.directory) != self.tree:
            raise OSError("document engine changed since sync")
        drop, _ = drop_argv()
        # Changing uid clears PDEATHSIG. Have setpriv restore it after the drop.
        port = _candidate_port()
        self._context = EngineContext(self.id, self.version, {"run": {"port": port}})
        context = self._context
        self.client = FirecrawlLocal(
            context, current=lambda: self._context is context and self._up()
        )
        return [
            *drop[:-1],
            "--pdeathsig=KILL",
            "--",
            str(self.directory / cargo.LAUNCHER),
            "--port",
            str(port),
        ]

    def _probe(self) -> bool:
        # The supervisor thread gets a separate adapter, never a lock or cached
        # probe shared with the event loop. A dead child cannot pass readiness.
        if not self.child.bound.is_set():
            return False
        ok = asyncio.run(FirecrawlLocal(self._context).health()).ok
        proc = self.child.proc
        return ok and proc is not None and proc.poll() is None

    def _up(self) -> bool:
        proc = self.child.proc
        return self.child.state == "up" and proc is not None and proc.poll() is None

    async def start(self) -> None:
        self.child.start()
        # A failed optional server must not hold up the router. The supervisor
        # continues the bounded retries in the background.
        try:
            async with asyncio.timeout(START_TIMEOUT_S):
                while not self._up() and self.child.state != "down":
                    await asyncio.sleep(0.05)
        except TimeoutError:
            pass

    async def stop(self) -> None:
        await asyncio.to_thread(self.child.stop)
        self.client = None

    async def health(self) -> Health:
        client = self.client
        if self._up() and client is not None:
            return await client.health()
        return Health(False, f"document server {self.child.state}, not ready")

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        client = self.client
        if client is None or not self._up():
            return EngineReply("failed", None, url, error="document server unavailable")
        return await client.fetch(url, opts)


def load(generation: Path, entry: dict[str, Any]) -> DocumentServer | None:
    directory = (generation / cargo.NAME).absolute()
    if (
        entry.get("kind") != "cargo"
        or entry.get("run_mode") != "server"
        or entry.get("resolved") != cargo.RESOLVED
        or entry.get("entry") != cargo.ENTRY
        or entry.get("cost") != "free"
        or entry.get("path") != str(directory)
        or not entry.get("tree_sha256")
        or not entry.get("binary_sha256")
        or "FIRECRAWL_API_KEY" in os.environ
    ):
        return None
    return DocumentServer(directory, entry["tree_sha256"])
