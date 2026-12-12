"""The engine interface: small, typed roles. The core talks to roles, never to libraries."""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

ReplyStatus = Literal["ok", "blocked", "failed", "not_found"]


@dataclass(frozen=True)
class FetchOpts:
    timeout_s: float = 15.0
    proxy: str | None = None
    max_bytes: int = 20_000_000


@dataclass
class EngineReply:
    status: ReplyStatus
    http_status: int | None
    final_url: str
    content_type: str = ""
    html: str = ""
    markdown: str = ""
    raw: bytes | None = None
    error: str = ""
    wall_s: float = 0.0


@dataclass(frozen=True)
class Health:
    ok: bool
    detail: str = ""


@dataclass
class EngineContext:
    engine_id: str
    version: str
    spec: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Engine(Protocol):
    id: str
    version: str

    async def start(self) -> None: ...

    async def health(self) -> Health: ...

    async def stop(self) -> None: ...


@runtime_checkable
class Fetcher(Engine, Protocol):
    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply: ...


@runtime_checkable
class MainContent(Engine, Protocol):
    def to_markdown(self, html: str, url: str) -> tuple[str, str]:
        """HTML in; (title, Markdown) out."""
        ...
