"""The engine interface: small, typed roles. The core talks to roles, never to libraries.

Roles (plan section 7). One engine may play several; the core registers it once per role.

- Fetcher: URL in, EngineReply out (HTML preferred, Markdown or raw bytes allowed).
- BrowserProvider: a page in a browser, callback-shaped for routes. The engine owns
  launch, profile, stealth and challenge solving; a route only gets the page inside
  its action. Server engines (Obscura over CDP) connect with a pinned Playwright
  client and pass its Page. The core never imports Playwright: Page is opaque here.
- DocParser: raw document bytes (PDF, Office) in, Markdown out.
- MainContent: page HTML in, main-content HTML out (select). The core takes the
  title from the page.
- Converter: HTML in, Markdown out (convert), one for every engine (plan 8.1). The
  bake-off in bench/convert chose html-to-markdown.
- Searcher: a query in, ranked hits out.

Engines know nothing about sites, budgets, sessions, the envelope or MCP.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

# A response that exceeds max_bytes is terminal, even with paid fallbacks.
ReplyStatus = Literal["ok", "blocked", "failed", "not_found", "too_large"]

# Cookies as Playwright's storage_state lists them. In memory only, never logged:
# every field that holds them has repr=False.
type Cookies = list[dict[str, Any]]

# A Playwright Page (or a compatible object) handed to a route's action. Opaque to
# the core on purpose: no browser library is imported here.
type Page = Any
type PageAction = Callable[[Page], Awaitable[None]]


@dataclass(frozen=True)
class PageWait:
    """What a browser waits for before capture. All bounded by the step timeout.

    selector: a CSS selector that must appear. text: text that must be visible.
    ms: a minimum wait. None of them set means the engine's own settle rule; an
    engine must not rely on networkidle (Obscura never reaches it).
    """

    selector: str | None = None
    text: str | None = None
    ms: int = 0

    @property
    def explicit(self) -> bool:
        return bool(self.selector or self.text or self.ms)


@dataclass(frozen=True)
class ResponseMatch:
    """A network answer a route wants kept, matched on URL substring and content type."""

    url_contains: str
    content_type: str = "json"


@dataclass(frozen=True)
class Captured:
    url: str
    status: int
    content_type: str
    body: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class FetchOpts:
    timeout_s: float = 15.0
    proxy: str | None = field(default=None, repr=False)  # may carry user:pass
    max_bytes: int = 20_000_000
    wait: PageWait | None = None
    cookies: Cookies | None = field(default=None, repr=False)
    want: frozenset[str] = frozenset({"html"})  # html, markdown, raw


@dataclass(frozen=True)
class BrowserOpts:
    timeout_s: float = 30.0
    proxy: str | None = field(default=None, repr=False)  # may carry user:pass
    max_bytes: int = 20_000_000
    wait: PageWait | None = None
    cookies: Cookies | None = field(default=None, repr=False)
    capture: tuple[ResponseMatch, ...] = ()


@dataclass(frozen=True)
class ParseOpts:
    """What a document parse is asked for. ocr: read scanned pages (RequestOpts.ocr);
    a parser without OCR says so in its reply instead of failing the call."""

    timeout_s: float = 60.0
    ocr: bool = False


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
    captured: list[Captured] = field(default_factory=list)
    credits: float = 0.0  # paid engines report what the call cost


@dataclass(frozen=True)
class Health:
    ok: bool
    detail: str = ""


@dataclass
class EngineContext:
    engine_id: str
    version: str
    spec: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SearchQuery:
    query: str
    limit: int = 10
    language: str = ""
    time_range: str = ""  # "", day, week, month, year
    categories: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str
    snippet: str = ""
    engine: str = ""  # the upstream source the searcher names, if any
    rank: int = 0
    published: str = ""  # ISO date when the source gives one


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
class BrowserProvider(Engine, Protocol):
    async def run_page(
        self, url: str, opts: BrowserOpts, action: PageAction | None = None
    ) -> EngineReply:
        """Open url, settle, run action(page) if given, capture. HTML in the reply."""
        ...


@runtime_checkable
class DocParser(Engine, Protocol):
    async def parse(
        self, raw: bytes, mime: str, url: str, opts: ParseOpts | None = None
    ) -> EngineReply:
        """Document bytes in; Markdown in the reply. opts: None means ParseOpts()."""
        ...


@runtime_checkable
class MainContent(Engine, Protocol):
    """Main-content selection (plan section 7): page HTML in, the main-content HTML
    out. One Converter (plan 8.1) turns that into Markdown; the core owns the title
    (the page's <title>) and the glue (frankenweb.envelope.convert).
    """

    def select(self, html: str, url: str) -> str:
        """The main-content part of html, as HTML; "" when nothing was found."""
        ...


@runtime_checkable
class Converter(Engine, Protocol):
    """HTML to Markdown (plan 8.1): the same converter for every engine's HTML.

    Both methods resolve relative links and bare #fragments against base_url (B2)
    and leave images out (alt text of linked images may stay).
    """

    def convert(self, html: str, base_url: str) -> str:
        """Main-content HTML (a MainContent selection) to Markdown."""
        ...

    def convert_page(self, html: str, base_url: str) -> str:
        """A whole page to Markdown with the converter's own boilerplate removal.

        The core uses it when the main-content selection kept the text of a listing
        page but dropped its links (frankenweb.envelope.convert.links_lost).
        """
        ...


@runtime_checkable
class Searcher(Engine, Protocol):
    async def search(self, q: SearchQuery) -> list[SearchHit]: ...


ROLES: dict[str, type] = {
    "fetcher": Fetcher,
    "browser": BrowserProvider,
    "doc_parser": DocParser,
    "main_content": MainContent,
    "converter": Converter,
    "searcher": Searcher,
}


def roles_of(engine: object) -> list[str]:
    """Every role an engine plays, in ROLES order."""
    return [name for name, proto in ROLES.items() if isinstance(engine, proto)]
