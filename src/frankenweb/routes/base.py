"""The site route interface: what a route gets from the core and what it gives back.

A route reads one kind of page that the generic chain cannot read in full (plan
section 9, [[site]] route = "..."). It runs before the chain for the URLs its site
rule matches. When it fails, the chain runs as usual, so a route only adds content
and never loses a page; a route may also stop the chain (an AliExpress slider:
the other steps would meet the same check).

Routes talk to engines through roles only (Fetcher, BrowserProvider, DocParser),
never to a library. A browser route's action uses nothing but the Playwright Page
API, so any BrowserProvider that passes a Page can play it.

Sessions are reached through the shared SessionStore protocol. Cookies
stay in memory, never in a log, a reply, a reason or the cache.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from ..engines.base import (
    BrowserOpts,
    BrowserProvider,
    Cookies,
    DocParser,
    EngineReply,
    Fetcher,
    FetchOpts,
    PageAction,
)
from ..envelope import budget
from ..envelope.types import Block
from ..extraction import FieldName, Observation
from ..judge import Thresholds
from ..sessions import Session as Session
from ..sessions import SessionError as SessionError
from ..sessions import SessionStore as SessionStore
from ..sessions import SessionUnreadable as SessionUnreadable

if TYPE_CHECKING:
    from ..chains import Pacer, RequestOpts
    from ..envelope.convert import Converted
    from ..payloads import Candidate, Discovery

# What a route needs from the core: a fetcher (the http step's free engine), a
# browser (the site rule's browser engine), an OCR parser (a DocParser with the
# "ocr" cap). A route whose needs are not met is skipped and the chain runs.
type Need = Literal["fetcher", "browser"]

# ok or partial: the route's page is the answer. failed: the chain runs as usual.
# blocked: the site turned the route away; the chain runs, and the vpn step may.
# final: stop here; the result is blocked (block=True) or an error.
type RouteStatus = Literal["ok", "partial", "failed", "blocked", "final"]

# The route's own page fetch may run to the route's limit. Its transfer timeout is
# set to end half this grace after that limit, and the limit waits up to this grace
# for it: curl reads a timed-out reply's headers and first bytes only on its own
# timeout, never when the transfer is cancelled.
PAGE_GRACE_S = 0.2


class ResponseTooLarge(budget.LimitExceeded):
    def __init__(self, content_length: int | None) -> None:
        self.content_length = content_length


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
    # The core converts a full page once, within the remaining route deadline.
    convert: Callable[[str, str], Awaitable[Converted]] | None = None

    # Apply before site-specific text clipping, after checking login evidence.
    mask: Callable[[str], str] | None = field(default=None, repr=False)
    thresholds: Thresholds = field(default_factory=Thresholds)
    pacer: Pacer | None = None
    resolved: Session | SessionError | None = field(default=None, repr=False)
    # The route's limit while route.run runs, set by the core.
    limit: asyncio.Timeout | None = field(default=None, repr=False)

    def _check_session(self) -> None:
        if isinstance(self.resolved, Session) and (
            self.resolved.name != self.session
            or not self.sessions
            or not self.sessions.current(self.resolved)
        ):
            raise SessionError("session changed during the request")

    async def load_session(self) -> Session | None:
        """Use the same read as Core's cache lookup, even when that read failed."""
        if isinstance(self.resolved, SessionError):
            raise self.resolved
        if self.resolved is not None:
            self._check_session()
            return self.resolved
        if self.sessions:
            self.resolved = await self.sessions.get(self.session)
        return self.resolved

    def reject_session(self) -> None:
        """Forget the session sent with a fetch that hit the site's sign-in barrier."""
        if self.sessions and isinstance(self.resolved, Session):
            self.sessions.reject(self.resolved)

    async def run_page(
        self,
        opts: BrowserOpts,
        action: PageAction | None = None,
        *,
        authenticated: bool = False,
        within_route_deadline: bool = False,
    ) -> EngineReply:
        if self.browser is None:
            raise RuntimeError("no browser")
        waited = await self.pacer.wait(self.url) if self.pacer else 0.0
        # A token can change while waiting for this host. Region defaults
        # alone are public and may still be sent after a failed session read.
        if authenticated:
            self._check_session()
        if within_route_deadline:
            # Start the browser with the time left after pacing so its capture
            # finish reserve fits inside the route's deadline.
            remaining = opts.timeout_s - waited
            when = self.limit.when() if self.limit is not None else None
            if when is not None:
                remaining = min(remaining, when - asyncio.get_running_loop().time())
            if remaining <= 0:
                raise TimeoutError
            opts = replace(opts, timeout_s=remaining)
        return _checked(await self.browser.run_page(self.url, opts, action))

    async def get(
        self,
        url: str,
        *,
        raw: bool = False,
        follow_redirects: bool = True,
        cookies: Cookies | None = None,
        bearer_token: str = "",
        user_agent: str = "",
        headers: dict[str, str] | None = None,
        max_bytes: int = 20_000_000,
        timeout_s: float | None = None,
        page: bool = False,
    ) -> EngineReply:
        """One request through the fetcher. Raises RuntimeError without one.

        page: the route's own page fetch, whose reply can name a document. A
        transfer still running at the route's limit ends on its own timeout, so
        that evidence (EngineReply.cut_document) is kept, not cancelled with it.
        """
        if self.fetcher is None:
            raise RuntimeError("no fetcher")
        if self.pacer:
            await self.pacer.wait(url)
        if cookies or bearer_token:
            self._check_session()
        timeout = timeout_s or self.timeout_s
        limit = self.limit if page else None
        when = limit.when() if limit is not None else None
        if when is not None:
            left = when - asyncio.get_running_loop().time()
            timeout = min(timeout, max(left, 0.0) + PAGE_GRACE_S / 2)
        opts = FetchOpts(
            timeout_s=timeout,
            max_bytes=max_bytes,
            follow_redirects=follow_redirects,
            cookies=cookies,
            bearer_token=bearer_token,
            user_agent=user_agent,
            headers=headers or {},
            want=frozenset({"raw"}) if raw else frozenset({"html"}),
        )
        transfer = self.fetcher.fetch(url, opts)
        reply = await transfer if limit is None or when is None else await _outlast(transfer, limit)
        raw_limit = max(max_bytes, budget.MAX_BYTES) if raw else budget.MAX_BYTES
        return _checked(reply, raw_limit=raw_limit)

    async def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        cookies: Cookies | None = None,
        bearer_token: str = "",
    ) -> EngineReply:
        """Read a JSON endpoint through the route's HTTP engine without redirects."""
        if self.fetcher is None:
            raise RuntimeError("no fetcher")
        if self.pacer:
            await self.pacer.wait(url)
        if cookies or bearer_token:
            self._check_session()
        opts = FetchOpts(
            timeout_s=self.timeout_s,
            follow_redirects=False,
            want=frozenset({"raw"}),
            post_json=payload,
            cookies=cookies,
            bearer_token=bearer_token,
        )
        return _checked(await self.fetcher.fetch(url, opts))

    async def post_form(
        self, url: str, payload: dict[str, str], *, headers: dict[str, str]
    ) -> EngineReply:
        """Send form data to a fixed API endpoint without following redirects."""
        if self.fetcher is None:
            raise RuntimeError("no fetcher")
        if self.pacer:
            await self.pacer.wait(url)
        opts = FetchOpts(
            timeout_s=self.timeout_s,
            follow_redirects=False,
            want=frozenset({"raw"}),
            post_form=payload,
            headers=headers,
        )
        return _checked(await self.fetcher.fetch(url, opts))


async def _outlast(
    fetch: Coroutine[object, object, EngineReply], limit: asyncio.Timeout
) -> EngineReply:
    """The reply of a transfer that may outlast the route's limit by its grace.

    When the limit expires first, the transfer gets PAGE_GRACE_S to end on its own
    timeout. A reply that names a document is returned, and the route ends on it.
    Any other outcome is the route's timeout, as before, so ordinary recovery
    stays the same. Any other cancellation, the caller's, cancels it at once.
    """
    task = asyncio.ensure_future(fetch)
    me = asyncio.current_task()
    before = me.cancelling() if me else 0
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as exc:
        # The limit's own expiry adds one cancel request; any more is the caller's.
        if not limit.expired() or (me is not None and me.cancelling() > before + 1):
            task.cancel()
            raise
        expired = exc
    try:
        await asyncio.wait({task}, timeout=PAGE_GRACE_S)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task.done() and not task.cancelled() and task.exception() is None:
        reply = task.result()
        if reply.cut_document is not None:
            return reply
    task.cancel()
    raise expired


def _checked(reply: EngineReply, *, raw_limit: int = budget.MAX_BYTES) -> EngineReply:
    """A route must not turn an oversized response into a retriable miss."""
    if reply.status == "too_large" or len(reply.raw or b"") > raw_limit:
        if raw_limit > budget.MAX_BYTES:
            raise ResponseTooLarge(reply.content_length)
        raise budget.LimitExceeded
    for text in (reply.html, reply.markdown):
        if len(text) > budget.MAX_BYTES // 4:
            budget.check_size(text)
    return reply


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
    # A short reason for tiers_tried and the stats: codes, counts, type names and at
    # most an address's origin and path. Never a query, user info, a cookie or page text.
    reason: str = ""
    # A real sign-in wall or CAPTCHA. With status final: the result is blocked, not error.
    block: bool = False
    # Steps the route already ran in effect (Amazon fetched the page with the http
    # engine): the chain skips them instead of asking the site again.
    tried: frozenset[str] = frozenset()
    # The page must not be cached (a logged-out sheet while a session is configured,
    # so the next fetch after a login is not served from the cache). For S2.3's cache.
    no_cache: bool = False
    # The cache key variant ("session" for logged-in sheets). For S2.3's cache.
    cache_variant: str = ""
    # The route's own page fetch timed out after its media type or first bytes named
    # a document (EngineReply.cut_document). The core ends the request there: no
    # other step, no guard and no enrichment.
    cut_document: Literal["pdf", "office"] | None = None
    # Facts the route found about the item or listing it proved it read (extraction.facts).
    # The runner counts them for intent, together with the ProductFacts block, and
    # reconciles them with the shared readers when the route kept its page.
    evidence: dict[FieldName, list[Observation]] = field(default_factory=dict, repr=False)
    evidence_page: EngineReply | None = field(default=None, repr=False)
    attachment: Candidate | None = field(default=None, repr=False)
    discovered: Discovery | None = field(default=None, repr=False)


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
        """Blocks, Markdown and evidence to add, or None. Never raises for a bad page."""
        ...


type RouteFactory = Callable[[], Route]
type Sleep = Callable[[float], Awaitable[None]]
