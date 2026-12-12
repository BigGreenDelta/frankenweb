"""The site route interface: what a route gets from the core and what it gives back.

A route reads one kind of page that the generic chain cannot read in full (plan
section 9, [[site]] route = "..."). It runs before the chain for the URLs its site
rule matches. When it fails, the chain runs as usual, so a route only adds content
and never loses a page; a route may also stop the chain (an AliExpress slider:
the other steps would meet the same check).

Routes talk to engines through roles only (Fetcher, BrowserProvider, DocParser),
never to a library. A browser route's action uses nothing but the Playwright Page
API, so any BrowserProvider that passes a Page can play it.

Sessions (S2.3) are reached through the small SessionStore protocol below; cookies
stay in memory, never in a log, a reply, a reason or the cache.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from ..engines.base import BrowserProvider, Cookies, DocParser, Fetcher, FetchOpts
from ..envelope.types import Block
from ..judge import Thresholds

if TYPE_CHECKING:
    from ..chains import RequestOpts

# What a route needs from the core: a fetcher (the http step's free engine), a
# browser (the site rule's browser engine), an OCR parser (a DocParser with the
# "ocr" cap). A route whose needs are not met is skipped and the chain runs.
type Need = Literal["fetcher", "browser"]

# ok or partial: the route's page is the answer. failed: the chain runs as usual.
# blocked: the site turned the route away; the chain runs, and the vpn step may.
# final: stop here; the result is blocked (block=True) or an error.
type RouteStatus = Literal["ok", "partial", "failed", "blocked", "final"]


# ---------------------------------------------------------------- sessions (S2.3)

# logged_in: the session carries a login for the site. expired: it is configured
# but its login cookies ran out or sit on another domain.
type SessionState = Literal["logged_in", "expired"]


@dataclass(frozen=True)
class Session:
    """One site session, in memory. repr never shows a cookie."""

    name: str
    state: SessionState
    cookies: Cookies = field(default_factory=list, repr=False)
    why: str = ""  # why the state is not logged_in; never a cookie value


class SessionError(RuntimeError):
    """A configured session could not be read (store locked, op failed). The message
    names the reason only, never a cookie or a token."""


@runtime_checkable
class SessionStore(Protocol):
    """The session store S2.3 builds. Routes need only this."""

    def configured(self, name: str) -> bool:
        """True when a session of this name is set up (it may still be unreadable)."""
        ...

    async def get(self, name: str) -> Session | None:
        """The session, or None when none is configured. Raises SessionError when one is
        configured but cannot be read."""
        ...

    def logged_in(self, name: str, cookies: Cookies) -> bool:
        """True when these cookies (a browser context's, after a page load) still carry
        the site's login, on the site's own login domain."""
        ...


# ---------------------------------------------------------------- context and result


@dataclass
class RouteContext:
    """What one route call gets. Engines are free ones only: a paid or metered engine
    is never handed to a route (the guard is asked about chain steps only)."""

    url: str  # the route's canonical URL for the page
    timeout_s: float
    opts: RequestOpts
    fetcher: Fetcher | None = None
    fetcher_id: str = ""
    browser: BrowserProvider | None = None
    browser_id: str = ""
    ocr: DocParser | None = None
    ocr_id: str = ""
    sessions: SessionStore | None = None
    session: str = ""  # the session name for this request: RequestOpts.session or the site's
    # html, url -> (title, Markdown): the core's main-content conversion.
    convert: Callable[[str, str], tuple[str, str]] | None = None

    thresholds: Thresholds = field(default_factory=Thresholds)

    async def get(
        self,
        url: str,
        *,
        raw: bool = False,
        follow_redirects: bool = True,
        cookies: Cookies | None = None,
        max_bytes: int = 20_000_000,
        timeout_s: float | None = None,
    ):
        """One request through the fetcher. Raises RuntimeError without one."""
        if self.fetcher is None:
            raise RuntimeError("no fetcher")
        opts = FetchOpts(
            timeout_s=timeout_s or self.timeout_s,
            max_bytes=max_bytes,
            follow_redirects=follow_redirects,
            cookies=cookies,
            want=frozenset({"raw"}) if raw else frozenset({"html"}),
        )
        return await self.fetcher.fetch(url, opts)


@dataclass
class RouteResult:
    status: RouteStatus
    engine_id: str = ""  # the engine that did the main work (EngineRef.id)
    title: str = ""
    markdown: str = ""
    blocks: list[Block] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    final_url: str = ""
    content_type: str = "text/markdown"
    # A short reason for tiers_tried and the stats: codes, counts and type names
    # only, never a URL, a cookie or page text.
    reason: str = ""
    block: bool = False  # with status final: the result is blocked, not error
    # Steps the route already ran in effect (Amazon fetched the page with the http
    # engine): the chain skips them instead of asking the site again.
    tried: frozenset[str] = frozenset()
    # The page must not be cached (a logged-out sheet while a session is configured,
    # so the next fetch after a login is not served from the cache). For S2.3's cache.
    no_cache: bool = False
    # The cache key variant ("session" for logged-in sheets). For S2.3's cache.
    cache_variant: str = ""


@runtime_checkable
class Route(Protocol):
    name: str
    needs: frozenset[Need]

    def target(self, url: str) -> str | None:
        """The canonical URL this route loads for url, or None when it does not apply."""
        ...

    async def run(self, ctx: RouteContext) -> RouteResult: ...


@runtime_checkable
class Enricher(Protocol):
    """A route that also adds to a page the chain found (Amazon: variants priced from
    whatever step returned the product page)."""

    async def enrich(self, ctx: RouteContext, html: str, final_url: str) -> RouteResult | None:
        """Blocks and Markdown to add, or None. Never raises for a bad page."""
        ...


type RouteFactory = Callable[[], Route]
type Sleep = Callable[[float], Awaitable[None]]
