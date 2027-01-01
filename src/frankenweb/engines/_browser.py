"""A BrowserProvider on a Playwright-API driver: Playwright or Patchright, in-process.

The browsers come from the generation's store (PR 14: frankenweb.kinds.browsers).
The core calls browsers.prepare_environ before any engine starts, which points
PLAYWRIGHT_BROWSERS_PATH at the generation's browsers and, as root, routes the
driver through browser-node so the driver and every browser run as fw with no
capabilities. Where op shares our uid it points the driver at a path that does not
exist, so a launch fails closed. This adapter therefore never passes an executable
path, never installs a browser, and never launches one before the first page.

Every page gets its own off-the-record context (launch() plus new_context()):
cookies a route passes stay in memory and never reach a profile on disk, and the
context is closed on every path. networkidle is never used (some browsers never
reach it). After load, follow the caller's PageWait or let a shell finish fetching data.
"""

import asyncio
import importlib
import logging
import re
import time
from collections.abc import Callable
from itertools import count
from typing import Any
from urllib.parse import unquote, urldefrag, urlsplit

from .. import judge, payloads
from . import reader
from .base import (
    BrowserOpts,
    Captured,
    EngineContext,
    EngineReply,
    Health,
    PageAction,
    PageWait,
    ReplyStatus,
    ResponseMatch,
    live_cookie,
)

LOG = logging.getLogger(__name__)
CAPTURE_IDS = count(1)

LOAD_SETTLE_S = 5.0  # the load event, at most this long after domcontentloaded
SHELL_FETCH_S = 2.0
REDIRECT_SETTLE_S = 2.0
POLL_S = 0.1
# Page-wide limits in addition to the per-body limit. Both drivers buffer
# response.body() and page.content() before returning them. These limits bound
# retained bodies and pending reads, not the browser's own network buffers.
MAX_CAPTURES = 32
MAX_CAPTURE_BYTES = 20_000_000
COOKIE_KEYS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/{major}.0.0.0 Safari/537.36"
)


def proxy_settings(proxy: str | None) -> dict[str, str] | None:
    """Playwright's proxy dict for a proxy URL that may carry user:pass."""
    if not proxy:
        return None
    parts = urlsplit(proxy)
    server = f"{parts.scheme or 'http'}://{parts.hostname}" + (
        f":{parts.port}" if parts.port else ""
    )
    out = {"server": server}
    if parts.username:
        out["username"] = unquote(parts.username)
        out["password"] = unquote(parts.password or "")
    return out


def cookie_list(cookies: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Cookies in the shape add_cookies takes; a cookie without a domain is dropped."""
    out = []
    for c in cookies or []:
        if not c.get("name") or not c.get("domain") or not live_cookie(c):
            continue
        item = {k: c[k] for k in COOKIE_KEYS if k in c and c[k] is not None}
        item.setdefault("path", "/")
        if item.get("sameSite") not in (None, "Strict", "Lax", "None"):
            item.pop("sameSite")
        if isinstance(item.get("expires"), int | float) and item["expires"] < 0:
            item.pop("expires")
        out.append(item)
    return out


def matches(m: ResponseMatch, url: str, content_type: str) -> bool:
    return m.matches_url(url) and (not m.content_type or m.content_type in content_type.lower())


def reply_status(code: int | None) -> ReplyStatus:
    if code in (404, 410):
        return "not_found"
    if code in (401, 403, 429, 503):
        return "blocked"
    if code is None or code >= 400:
        return "failed"
    return "ok"


def navigation_failure(exc: Exception) -> str:
    if type(exc).__name__ == "TimeoutError":
        return "browser navigation timed out"
    # Chromium puts its error code before the requested URL in Page.goto errors.
    match = re.match(r"Page\.goto: net::(ERR_[A-Z0-9_]+)\b", str(exc))
    if match:
        return f"browser navigation failed ({match[1]})"
    return f"browser failed ({type(exc).__name__})"


def _left_ms(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    # Both drivers interpret zero as disabling their timeout.
    return max(1.0, left * 1000)


def _readable_chars(html: str, url: str) -> int:
    return judge.visible_text(reader.DEFAULT.select(html, url))[0]


def _same_origin(first: str, second: str) -> bool:
    a, b = urlsplit(first), urlsplit(second)
    return a.scheme in {"http", "https"} and (a.scheme, a.netloc) == (b.scheme, b.netloc)


async def _redirected_reload(original: str, document: Any) -> bool:
    """The server permanently expanded a reloaded short URL by one path segment."""
    if document.status != 200 or not _same_origin(original, document.url):
        return False
    source, target = urlsplit(original), urlsplit(document.url)
    parent, _, slug = target.path.rpartition("/")
    if not parent or parent != source.path.rstrip("/") or target.query != source.query:
        return False
    if not slug or unquote(slug).casefold() in {"login", "log-in", "signin", "sign-in"}:
        return False
    previous = document.request.redirected_from
    if previous is None or previous.url != original or previous.redirected_from is not None:
        return False
    redirect = await previous.response()
    return redirect is not None and redirect.status in (301, 308)


class PageBrowser:
    """Base class: subclasses set module ("playwright" or "patchright") and caps."""

    module = "playwright"
    caps: frozenset[str] = frozenset({"js_render", "browser_session", "response_capture"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        self._driver: Any = None
        self._browser: Any = None
        self._lock = asyncio.Lock()
        self._last_error = ""

    def _api(self) -> Any:
        return importlib.import_module(f"{self.module}.async_api")

    async def start(self) -> None:
        self._api()  # fail early if the package is missing; no browser starts here

    async def stop(self) -> None:
        async with self._lock:
            browser, driver = self._browser, self._driver
            self._browser = self._driver = None
        try:
            if browser is not None:
                await browser.close()
        finally:
            if driver is not None:
                await driver.stop()

    async def health(self) -> Health:
        if self._last_error:
            return Health(False, self._last_error)
        return Health(True, "running" if self._browser is not None else "starts on first page")

    async def _ensure(self) -> Any:
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            try:
                if self._driver is None:
                    self._driver = await self._api().async_playwright().start()
                self._browser = await self._driver.chromium.launch(headless=True)
            except Exception as exc:
                self._last_error = f"launch failed: {type(exc).__name__}"
                raise
            self._last_error = ""
            return self._browser

    async def _settle(
        self, page: Any, wait: PageWait | None, deadline: float, load_deadline: float | None = None
    ) -> None:
        timeout = min(LOAD_SETTLE_S * 1000, _left_ms(deadline))
        if load_deadline is not None:
            timeout = min(timeout, (load_deadline - time.monotonic()) * 1000)
        if timeout > 0:
            try:
                await page.wait_for_load_state("load", timeout=timeout)
            except Exception:  # noqa: BLE001, S110 - a page that never fires load is still read
                pass
        _left_ms(deadline)
        if wait is None:
            return
        if wait.selector:
            selector_timeout = _left_ms(deadline)
            if wait.selector_timeout_ms is not None:
                selector_timeout = min(selector_timeout, wait.selector_timeout_ms)
            await page.wait_for_selector(wait.selector, timeout=selector_timeout)
        if wait.text:
            await page.wait_for_function(
                "t => document.body && document.body.innerText.includes(t)",
                arg=wait.text,
                timeout=_left_ms(deadline),
            )
        if wait.ms:
            await page.wait_for_timeout(min(float(wait.ms), _left_ms(deadline)))

    async def _settle_redirect(
        self,
        page: Any,
        resp: Any,
        latest: Callable[[], Any],
        deadline: float,
        probe: Callable[[str], bool],
    ) -> tuple[str, str, Any]:
        original_url = page.url
        initial_url = resp.url
        if not _same_origin(initial_url, original_url):
            return "", "", resp
        before = await page.content()
        if page.url != original_url:
            return "", "", resp
        original_response = latest()
        if original_response is None or original_response.url != urldefrag(original_url).url:
            original_response = resp

        def changed(url: str) -> bool:
            return urldefrag(url).url != urldefrag(initial_url).url

        remaining = min(REDIRECT_SETTLE_S, deadline - time.monotonic() - 0.2)
        if remaining <= 0 or not probe(before):
            return before, original_url, original_response
        try:
            async with asyncio.timeout(remaining):
                await page.wait_for_url(changed, wait_until="commit", timeout=remaining * 1000)
                final_url = page.url
                if not _same_origin(initial_url, final_url):
                    return before, original_url, original_response
                await page.wait_for_load_state("domcontentloaded", timeout=_left_ms(deadline))
                candidate = await page.content()
        except TimeoutError, self._api().TimeoutError:
            return before, original_url, original_response
        if page.url == final_url:
            response = latest()
            if response is not None and response.url == urldefrag(final_url).url:
                return candidate, final_url, response
            # History API changes have no document response.
            return candidate, final_url, original_response
        return before, original_url, original_response

    async def run_page(
        self, url: str, opts: BrowserOpts, action: PageAction | None = None
    ) -> EngineReply:
        start = time.monotonic()
        capture_id = next(CAPTURE_IDS) if any(m.label for m in opts.capture) else None
        stopped: tuple[str, int, int] | None = None
        limit = asyncio.timeout(opts.timeout_s)

        def stop(label: str, status: int) -> None:
            nonlocal stopped
            if not limit.expired() and stopped is None:
                stopped = label, status, round((time.monotonic() - start) * 1000)
                limit.reschedule(asyncio.get_running_loop().time())

        try:
            async with limit:
                return await self._run_page(url, opts, action, start, stop, capture_id)
        except TimeoutError:
            elapsed = time.monotonic() - start
            if stopped is not None:
                label, status, at_ms = stopped
                LOG.info(
                    "capture id=%s stopped target=%s reason=challenge status=%d ms=%d",
                    capture_id,
                    label,
                    status,
                    at_ms,
                )
                return EngineReply(
                    "blocked", status, url, error="capture-access-stop", wall_s=elapsed
                )
            if capture_id is not None:
                LOG.info(
                    "capture id=%d stopped reason=deadline ms=%d", capture_id, round(elapsed * 1000)
                )
            return EngineReply(
                "failed",
                None,
                url,
                error="TimeoutError",
                wall_s=elapsed,
                transport_failure="browser deadline exceeded",
            )
        except asyncio.CancelledError:
            if capture_id is not None:
                LOG.info(
                    "capture id=%d stopped reason=cancelled ms=%d",
                    capture_id,
                    round((time.monotonic() - start) * 1000),
                )
            raise

    async def _run_page(
        self,
        url: str,
        opts: BrowserOpts,
        action: PageAction | None,
        start: float,
        stop: Callable[[str, int], None],
        capture_id: int | None,
    ) -> EngineReply:
        deadline = start + opts.timeout_s
        # Keep most of even a short timeout available for capturing data.
        reserve = min(opts.capture_finish_reserve_s, opts.timeout_s / 10)
        capture_deadline = deadline - reserve
        browser = await self._ensure()
        major = str(getattr(browser, "version", "") or "140").split(".")[0]
        context = await browser.new_context(
            user_agent=UA.format(major=major),
            locale="en-US",
            viewport={"width": 1366, "height": 768},
            proxy=proxy_settings(opts.proxy),
        )
        captured: list[Captured] = []
        reads: list[asyncio.Task] = []
        public_reads: list[asyncio.Task] = []
        hit: set[int] = set()
        remaining = MAX_CAPTURE_BYTES
        retained_bytes = snapshot_bytes = 0
        recovery_limited = False
        recovering = bool(opts.recovery_selector)
        reading = asyncio.Lock()
        listening = True
        refreshing = False
        capture_limited = False
        capture_reason = "no-wait"

        def exhausted() -> bool:
            return len(reads) >= MAX_CAPTURES or remaining <= 0

        try:
            if opts.observe and await context.cookies():
                raise ValueError("browser context was not empty")
            cookies = cookie_list(opts.cookies)
            if cookies:
                await context.add_cookies(cookies)
            if opts.skip_resources:
                skip = opts.skip_resources

                async def gate(route: Any) -> None:
                    if route.request.resource_type in skip:
                        await route.abort()
                    else:
                        await route.continue_()

                await context.route("**/*", gate)
            page = await context.new_page()
            # The chain supplies a redirect probe for automatic renders of shells.
            # Their loading text can disappear before the data reaches the DOM.
            pending: set[Any] = set()
            if opts.redirect_probe is not None:

                def track(request: Any) -> None:
                    if request.resource_type in {"fetch", "xhr"} and _same_origin(url, request.url):
                        pending.add(request)

                # Patchright stores its wrapper on the callback. Built-in methods
                # such as set.discard cannot hold that attribute.
                def untrack(request: Any) -> None:
                    pending.discard(request)

                page.on("request", track)
                page.on("requestfinished", untrack)
                page.on("requestfailed", untrack)

            document_response: Any = None
            ready_document: Any = None
            document_ready = asyncio.Event()
            public_read = (
                opts.public_payloads and not cookies and not opts.proxy and not opts.capture
            )

            def on_ready() -> None:
                nonlocal ready_document
                ready_document = document_response
                document_ready.set()

            if public_read:
                page.on("domcontentloaded", on_ready)

            # Response hook and task registration follow the maintainer's
            # crawler/site_routes.py changes in fork commit 7ec3d32.
            def on_response(response: Any) -> None:
                nonlocal capture_limited, listening, document_response
                if not listening:
                    return
                headers = response.headers or {}
                if (
                    (opts.redirect_probe is not None or public_read)
                    and response.request.resource_type == "document"
                    and response.request.frame == page.main_frame
                    and response.status not in (204, 205)
                    and headers.get("content-disposition", "").partition(";")[0].strip().lower()
                    != "attachment"
                ):
                    document_response = response
                if refreshing:
                    return  # a slow payload must not hold up a page that has settled
                if (
                    opts.capture_challenge
                    and headers.get("cf-mitigated", "").lower() == "challenge"
                    and (label := opts.capture_challenge(response.url))
                ):
                    listening = False
                    stop(label, response.status)
                    return
                ctype = str(headers.get("content-type", ""))
                which = [i for i, m in enumerate(opts.capture) if matches(m, response.url, ctype)]
                public = (
                    opts.public_payloads
                    and not cookies
                    and response.status == 200
                    and response.url != url
                    and bool(payloads.safe_url(url, response.url))
                    and payloads.public_cache_control(headers.get("cache-control", ""))
                    and payloads.public_variation(headers.get("vary", ""))
                    and "set-cookie" not in headers
                    and response.request.method == "GET"
                    and response.request.resource_type not in {"script", "stylesheet", "font"}
                )
                if not which and not public:
                    return
                if not which and len(public_reads) >= MAX_CAPTURES:
                    capture_limited = True
                    return
                if which and exhausted():
                    return

                elapsed_ms = round((time.monotonic() - start) * 1000)
                for i in which:
                    if label := opts.capture[i].label:
                        LOG.info(
                            "capture id=%s response target=%s status=%d ms=%d",
                            capture_id,
                            label,
                            response.status,
                            elapsed_ms,
                        )

                def log_verdict(i: int, verdict: str) -> None:
                    if label := opts.capture[i].label:
                        LOG.info(
                            "capture id=%s validation target=%s ms=%d verdict=%s",
                            capture_id,
                            label,
                            elapsed_ms,
                            verdict,
                        )

                async def read() -> None:
                    nonlocal remaining, retained_bytes, recovery_limited
                    # Check the budget in arrival order and never ask the
                    # driver for several potentially large bodies at once.
                    async with reading:
                        if which and remaining <= 0:
                            for i in which:
                                log_verdict(i, "capture-limit")
                            return
                        length = (response.headers or {}).get("content-length")
                        size = None
                        if length is not None:
                            try:
                                size = int(length)
                            except ValueError:
                                for i in which:
                                    log_verdict(i, "invalid-length")
                                return
                        if public and not which:
                            media = payloads.media_type(ctype)
                            if (
                                size is None
                                or not 0 < size <= payloads.MAX_BODY
                                or headers.get("content-encoding", "identity") != "identity"
                                or not payloads.text_media(media)
                            ):
                                captured.append(
                                    Captured(
                                        response.url, response.status, ctype, public=True, size=size
                                    )
                                )
                                return
                        if which and size is not None and size > remaining:
                            for i in which:
                                log_verdict(i, "capture-limit")
                            return
                        allowance = opts.max_bytes - snapshot_bytes - retained_bytes
                        if recovering and size is not None and size > allowance:
                            recovery_limited = True
                            return
                        try:
                            body = await response.body()
                        except Exception:  # noqa: BLE001 - redirects can have no body
                            body = b""
                        if which and len(body) > remaining:
                            remaining = 0
                            for i in which:
                                log_verdict(i, "capture-limit")
                            return
                        if (
                            recovering
                            and len(body) > opts.max_bytes - snapshot_bytes - retained_bytes
                        ):
                            recovery_limited = True
                            return
                        if public and not which and not payloads.safe_text(body):
                            return
                        if which:
                            remaining -= len(body)
                        retained_bytes += len(body)
                        candidate = Captured(
                            response.url,
                            response.status,
                            ctype,
                            body[: opts.max_bytes],
                            public=public,
                            size=size,
                        )
                        captured.append(candidate)
                        for i in which:
                            match = opts.capture[i]
                            verdict = "valid"
                            if match.validate is not None:
                                verdict = (
                                    "http-status"
                                    if candidate.status != 200
                                    else match.validate(candidate)
                                )
                            log_verdict(i, verdict)
                            if verdict in ("valid", "partial"):
                                hit.add(i)

                (reads if which else public_reads).append(asyncio.ensure_future(read()))

            if (
                opts.capture
                or opts.public_payloads
                or opts.capture_challenge
                or opts.redirect_probe
            ):
                page.on("response", on_response)
            finish = opts.observe(url, await context.cookies(url)) if opts.observe else None
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=_left_ms(deadline))
            await self._settle(page, opts.wait, deadline, capture_deadline if reserve else None)
            if opts.capture and opts.capture_ms:
                until = min(capture_deadline, time.monotonic() + opts.capture_ms / 1000)
                want = set(range(len(opts.capture)))
                capture_reason = "deadline" if until == capture_deadline else "wait-expired"
                while time.monotonic() < until:
                    if all(r.done() for r in reads):
                        matched = bool(hit) if opts.capture_any else want <= hit
                        if matched:
                            capture_reason = "usable-matches"
                            break
                        if exhausted():
                            capture_reason = "capture-limit"
                            break
                    await asyncio.sleep(min(POLL_S, max(0, until - time.monotonic())))
            if action is not None:
                await action(page)
            html = ""
            recovery_note = ""
            snapshot_url = ""
            # A public page can reload itself after a 401, possibly via a permanent redirect.
            # Keep the response paired with the DOM, even during the initial settle.
            if (
                public_read
                and resp is not None
                and resp.status == 401
                and "www-authenticate" not in resp.headers
            ):
                wait_s = min(LOAD_SETTLE_S, deadline - time.monotonic() - 0.2)
                if wait_s > 0 and (ready_document is None or ready_document is resp):
                    document_ready.clear()
                    try:
                        async with asyncio.timeout(wait_s):
                            await document_ready.wait()
                    except TimeoutError:
                        pass
                first = resp
                while ready_document is not None and ready_document is not resp:
                    shown = ready_document
                    if shown.url != urldefrag(page.url).url:
                        break
                    if shown.url != first.url and not await _redirected_reload(first.url, shown):
                        break
                    await self._settle(page, opts.wait, deadline)
                    try:
                        candidate = await page.content()
                    except Exception:  # noqa: BLE001 - it navigated again: read the next one
                        candidate = ""
                    if candidate and shown is ready_document is document_response:
                        if shown.url != urldefrag(page.url).url:
                            break
                        resp, html, snapshot_url = shown, candidate, page.url
                        break
                    _left_ms(deadline)
                    await asyncio.sleep(POLL_S)
            elif opts.redirect_probe is not None and resp is not None and resp.status == 200:
                initial_url, initial_document = page.url, document_response
                html, snapshot_url, resp = await self._settle_redirect(
                    page, resp, lambda: document_response, deadline, opts.redirect_probe
                )

                # Only refresh the original document. A redirect or a failed read
                # must leave the settled URL, response and snapshot together.
                def unchanged() -> bool:
                    return (
                        initial_url == snapshot_url == page.url
                        and document_response is initial_document
                    )

                try:
                    wait_s = min(SHELL_FETCH_S, deadline - time.monotonic() - 0.2)
                    if pending and html and resp.status == 200 and unchanged() and wait_s > 0:
                        refreshing = True
                        async with asyncio.timeout(wait_s):
                            # Leave one poll for the snapshot even on long-polling pages.
                            until = time.monotonic() + wait_s - POLL_S
                            while unchanged() and (left := until - time.monotonic()) > 0:
                                quiet = not pending
                                await asyncio.sleep(min(POLL_S, left))
                                if quiet and not pending:
                                    break
                            candidate = await page.content() if unchanged() else ""
                        # A larger page can have less text once the reader removes menus.
                        if (
                            candidate
                            and unchanged()
                            and len(candidate) <= opts.max_bytes
                            and len(candidate.encode()) <= opts.max_bytes
                            and _readable_chars(candidate, snapshot_url)
                            >= _readable_chars(html, snapshot_url)
                        ):
                            html = candidate
                except Exception:  # noqa: BLE001, S110 - keep the settled snapshot
                    pass
            code = resp.status if resp is not None else None
            if opts.recovery_probe is not None and code == 200:
                original_url = page.url or url
                html = await page.content()
                snapshot_bytes = len(html.encode())
                remaining_s = deadline - time.monotonic() - 0.2
                if remaining_s <= 0:
                    recovery_note = "deadline reached"
                elif recovery_limited or snapshot_bytes + retained_bytes > opts.max_bytes:
                    recovery_note = "response size limit"
                elif await opts.recovery_probe(html, original_url, tuple(captured), remaining_s):
                    try:
                        # Save time for the second snapshot and the core's final assessment.
                        wait_s = deadline - time.monotonic() - 0.2
                        if wait_s <= 0:
                            raise TimeoutError
                        await page.wait_for_selector(opts.recovery_selector, timeout=wait_s * 1000)
                    except Exception as exc:  # noqa: BLE001 - messages can hold page data
                        recovery_note = (
                            "deadline reached"
                            if type(exc).__name__ == "TimeoutError"
                            else "readiness unavailable"
                        )
                    else:
                        candidate = await page.content()
                        snapshot_bytes += len(candidate.encode())
                        if snapshot_bytes + retained_bytes > opts.max_bytes:
                            recovery_note = "response size limit"
                        elif page.url != original_url:
                            return EngineReply(
                                "failed", code, original_url, recovery_note="page changed"
                            )
                        else:
                            html = candidate
                if page.url != original_url:
                    return EngineReply("failed", code, original_url, recovery_note="page changed")
            listening = False
            if reads or public_reads:
                remaining_s = _left_ms(deadline) / 1000
                # An unfinished response body must leave the same time for finalization.
                if remaining_s > reserve:
                    await asyncio.wait([*reads, *public_reads], timeout=remaining_s - reserve)
            _left_ms(deadline)
            html = html or await page.content()
            if recovering and (
                recovery_limited
                or (snapshot_bytes or len(html.encode())) + retained_bytes > opts.max_bytes
            ):
                recovery_note = "response size limit"
            headers = (resp.headers or {}) if resp is not None else {}
            status = reply_status(code)
            if len(html) > opts.max_bytes or len(html.encode()) > opts.max_bytes:
                if status != "not_found":
                    status = "too_large"
                html = ""
            reply = EngineReply(
                status,
                code,
                snapshot_url or page.url or url,
                str(headers.get("content-type", "text/html")),
                html=html,
                captured=list(captured),
                capture_limited=capture_limited,
                wall_s=time.monotonic() - start,
                recovery_note=recovery_note,
                cloudflare_challenge=headers.get("cf-mitigated", "").lower() == "challenge",
            )
            if capture_id is not None:
                LOG.info(
                    "capture id=%d stopped reason=%s ms=%d",
                    capture_id,
                    capture_reason,
                    round((time.monotonic() - start) * 1000),
                )
            if finish:
                finish(reply)
            return reply
        except Exception as exc:  # noqa: BLE001 - the type only: messages may hold URLs
            if capture_id is not None:
                LOG.info(
                    "capture id=%d stopped reason=%s ms=%d",
                    capture_id,
                    "deadline" if isinstance(exc, TimeoutError) else "browser-error",
                    round((time.monotonic() - start) * 1000),
                )
            return EngineReply(
                "failed",
                None,
                url,
                error=type(exc).__name__,
                transport_failure=navigation_failure(exc),
                captured=list(captured),
                wall_s=time.monotonic() - start,
            )
        finally:
            listening = False
            for r in [*reads, *public_reads]:
                if not r.done():
                    r.cancel()
            try:
                # The outer cancellation can already have fired during navigation.
                # Start closing even then, without waiting forever on a dead driver.
                # Keep part of the capture reserve for route rendering after close.
                cleanup_deadline = deadline - reserve / 2
                async with asyncio.timeout(max(0.0, cleanup_deadline - time.monotonic())):
                    await context.close()
            except Exception:  # noqa: BLE001, S110 - the browser may already be gone
                pass
