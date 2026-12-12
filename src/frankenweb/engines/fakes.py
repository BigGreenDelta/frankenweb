"""Small fake engines for tests, one per role. No network, no browser.

Each records its calls so a test can assert what ran (and that a paid fake never did).
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from .base import (
    BrowserOpts,
    EngineReply,
    FetchOpts,
    Health,
    PageAction,
    ParseOpts,
    SearchHit,
    SearchQuery,
)

type Reply = EngineReply | Callable[[str], EngineReply] | Exception


def _answer(reply: Reply, url: str) -> EngineReply:
    if isinstance(reply, Exception):
        raise reply
    if isinstance(reply, EngineReply):
        return reply
    return reply(url)


@dataclass
class _Base:
    id: str
    version: str = "0.0.0"
    healthy: bool = True
    calls: list[str] = field(default_factory=list)

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def health(self) -> Health:
        return Health(self.healthy, "" if self.healthy else "fake down")


@dataclass
class FakeFetcher(_Base):
    reply: Reply = field(default_factory=lambda: EngineReply("failed", None, ""))
    opts: list[FetchOpts] = field(default_factory=list)

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        self.calls.append(url)
        self.opts.append(opts)
        return _answer(self.reply, url)


@dataclass
class FakeBrowser(_Base):
    reply: Reply = field(default_factory=lambda: EngineReply("failed", None, ""))
    page: object = None
    opts: list[BrowserOpts] = field(default_factory=list)

    async def run_page(
        self, url: str, opts: BrowserOpts, action: PageAction | None = None
    ) -> EngineReply:
        self.calls.append(url)
        self.opts.append(opts)
        if action is not None:
            await action(self.page)
        return _answer(self.reply, url)


@dataclass
class FakeDocParser(_Base):
    markdown: str = "# Document\n\ntext"
    seen: list[tuple[int, str]] = field(default_factory=list)
    opts: list[ParseOpts | None] = field(default_factory=list)

    async def parse(
        self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
    ) -> EngineReply:
        self.calls.append(url)
        self.seen.append((len(raw), mime))
        self.opts.append(opts)
        return EngineReply("ok", 200, url, "text/markdown", markdown=self.markdown)


@dataclass
class FakeSearcher(_Base):
    hits: list[SearchHit] = field(default_factory=list)

    async def search(self, q: SearchQuery) -> list[SearchHit]:
        self.calls.append(q.query)
        return self.hits[: q.limit]
