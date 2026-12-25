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

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

# A response that exceeds max_bytes is terminal, even with paid fallbacks.
ReplyStatus = Literal["ok", "blocked", "failed", "not_found", "too_large"]

# Cookies as Playwright's storage_state lists them. In memory only, never logged:
# every field that holds them has repr=False.
type Cookies = list[dict[str, Any]]


def live_cookie(cookie: dict[str, Any]) -> bool:
    """Playwright marks session cookies with -1 or no expiry."""
    expires = cookie.get("expires", -1)
    return isinstance(expires, int | float) and (expires == -1 or expires > time.time())


def request_cookies(url: str, cookies: Cookies | None) -> Cookies:
    """Only cookies valid for this request, including its path and transport."""
    parts = urlsplit(url)
    host, path = parts.hostname or "", parts.path or "/"
    out = []
    for c in cookies or []:
        if not c.get("name") or not live_cookie(c) or (c.get("secure") and parts.scheme != "https"):
            continue
        raw = str(c.get("domain") or "").lower()
        domain = raw.removeprefix(".")
        if not domain or not (host == domain or (raw.startswith(".") and host.endswith(raw))):
            continue
        scope = str(c.get("path") or "/")
        if path == scope or path.startswith(scope if scope.endswith("/") else scope + "/"):
            out.append(c)
    return out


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
    selector_timeout_ms: int | None = None

    @property
    def explicit(self) -> bool:
        return bool(self.selector or self.text or self.ms)


CaptureVerdict = Literal["valid", "partial", "invalid-json", "invalid-shape"]


@dataclass(frozen=True)
class ResponseMatch:
    """A network answer a route wants kept, matched on URL substring and content type."""

    url_contains: str
    content_type: str = "json"  # a substring of the answer's content type; "" for any
    origin: str = ""  # when set, url_contains must equal the path on this origin
    label: str = ""  # static diagnostic label supplied by the route
    validate: Callable[[Captured], CaptureVerdict] | None = field(
        default=None, repr=False, compare=False
    )

    def matches_url(self, url: str) -> bool:
        if not self.origin:
            return self.url_contains in url
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        return (
            f"{parts.scheme}://{parts.netloc.lower()}" == self.origin
            and parts.path == self.url_contains
        )


@dataclass(frozen=True)
class Captured:
    url: str
    status: int
    content_type: str
    body: bytes = field(default=b"", repr=False)
    public: bool = False
    size: int | None = None


@dataclass(frozen=True)
class FetchOpts:
    timeout_s: float = 15.0
    proxy: str | None = field(default=None, repr=False)  # may carry user:pass
    max_bytes: int = 20_000_000
    wait: PageWait | None = None
    cookies: Cookies | None = field(default=None, repr=False)
    want: frozenset[str] = frozenset({"html"})  # html, markdown, raw
    follow_redirects: bool = True
    public_address: str = ""  # single verified address for an explicitly selected payload
    post_json: dict[str, Any] | None = field(default=None, repr=False)
    bearer_token: str = field(default="", repr=False)
    user_agent: str = ""
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    post_form: dict[str, str] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class BrowserOpts:
    timeout_s: float = 30.0
    proxy: str | None = field(default=None, repr=False)  # may carry user:pass
    max_bytes: int = 20_000_000
    wait: PageWait | None = None
    cookies: Cookies | None = field(default=None, repr=False)
    capture: tuple[ResponseMatch, ...] = ()
    # Routes (S2.2). The engine listens for capture before it navigates. After the
    # page loaded it waits up to capture_ms until every match (capture_any: any
    # match) has an answer accepted by its validator, when supplied.
    # 0: no wait for captures.
    capture_ms: int = 0
    capture_any: bool = False
    # Scope explicit challenge signals to the route's labeled endpoints.
    capture_challenge: Callable[[str], str | None] | None = field(
        default=None, repr=False, compare=False
    )
    public_payloads: bool = False
    # Resource types the page may not load (Playwright resource types: image, media,
    # font, stylesheet). The engine aborts those requests.
    skip_resources: frozenset[str] = frozenset()
    # Optional in-process check of the actual context before navigation.
    # Its completion callback sees the exact reply from that navigation.
    observe: Callable[[str, Cookies], Callable[[EngineReply], None]] | None = field(
        default=None, repr=False, compare=False
    )
    recovery_selector: str = ""
    recovery_probe: Callable[[str, str, tuple[Captured, ...], float], Awaitable[bool]] | None = (
        field(default=None, repr=False, compare=False)
    )
    redirect_probe: Callable[[str], bool] | None = field(default=None, repr=False, compare=False)

    # Reserve time after capture for the page snapshot and the route's result.
    capture_finish_reserve_s: float = 0.0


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
    captured: list[Captured] = field(default_factory=list, repr=False)
    credits: float = 0.0  # paid engines report what the call cost
    # A transfer that timed out after a successful final response with a body
    # (200, 203, 206 and so on) whose media type or first bytes name a document.
    # Only the kind is kept: the cut bytes are never returned or parsed.
    cut_document: Literal["pdf", "office"] | None = None
    public: bool = False
    capture_limited: bool = False
    recovery_note: str = ""
    redirect_to: str = field(default="", repr=False)
    content_disposition: str = field(default="", repr=False)
    content_length: int | None = None
    cloudflare_challenge: bool = False
    # Locally classified transport failures safe to include in an envelope.
    # Engine error messages can contain request data.
    transport_failure: str = ""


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
    engines: tuple[str, ...] = ()
    safesearch: int = 1
    pageno: int = 1
    max_retries: int = 3
    providers: tuple[str, ...] = ()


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
