"""A CPU DocParser. A fresh interpreter bounds native memory and cancellation."""

import asyncio
import os
import sys
from urllib.parse import urlsplit

from ..envelope.budget import MAX_BYTES
from ..workers.client import SAME_UID_DROP, drop_argv
from .base import EngineContext, EngineReply, Health, ParseOpts

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _command(mode: str, version: str) -> list[str]:
    drop = drop_argv()[0] if os.geteuid() == 0 else SAME_UID_DROP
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
    ]


class Docling:
    caps = frozenset({"pdf", "docx"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        self._lock = asyncio.Lock()
        self._stopped = False
        self._child: asyncio.subprocess.Process | None = None
        self._ready = False

    async def start(self) -> None:
        self._stopped = False

    async def stop(self) -> None:
        self._stopped = True
        self._ready = False
        child = self._child
        if child and child.returncode is None:
            child.kill()
        async with self._lock:
            self._child = None  # Conversion has drained the pipes and reaped its child.

    async def _run(self, mode: str, raw: bytes, seconds: float) -> tuple[int, bytes]:
        async with asyncio.timeout(seconds), self._lock:
            if self._stopped:
                raise asyncio.CancelledError
            proc = await asyncio.create_subprocess_exec(
                *_command(mode, self.version),
                env={
                    "HF_HUB_OFFLINE": "1",
                    "PYTHON_DOTENV_DISABLED": "1",
                    "OPENBLAS_NUM_THREADS": "1",
                    "MALLOC_ARENA_MAX": "2",
                },
                cwd="/",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._child = proc
            try:
                if self._stopped:
                    raise asyncio.CancelledError
                data, _ = await proc.communicate(raw)
                if self._stopped:
                    raise asyncio.CancelledError
                return await proc.wait(), data
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.communicate()
                self._child = None

    async def health(self) -> Health:
        if self._stopped:
            return Health(False, "stopped")
        if not self._ready:
            try:
                code, data = await self._run("check", b"", 10)
            except OSError:
                return Health(False, "Docling probe unavailable")
            self._ready = code == 0 and data == b"ready"
        return Health(self._ready, "native PDF and DOCX" if self._ready else "Docling unavailable")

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
            self._ready = False
            return EngineReply("failed", None, url, error="Docling unavailable")
        if code == 2 or len(data) > MAX_BYTES:
            return EngineReply("too_large", None, url)
        if code or not data.strip():
            if code == 3:
                self._ready = False
            return EngineReply("failed", None, url, error="incomplete Docling conversion")
        self._ready = True
        return EngineReply("ok", 200, url, content, markdown=data.decode())
