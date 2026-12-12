"""Scrapling's AsyncFetcher as the plain HTTP engine (curl_cffi with TLS impersonation)."""

import logging
import time
from typing import Any

from .base import EngineContext, EngineReply, FetchOpts, Health, ReplyStatus, request_cookies

# Scrapling logs complete URLs, including signed seller queries. Override its
# context-local logger for this call without changing other tasks' log levels.
_QUIET = logging.Logger("frankenweb.scrapling")
_QUIET.disabled = True


class HttpEngine:
    caps = frozenset({"static_http", "tls_impersonation", "raw_bytes"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        self._health = ctx.spec.get("health") or {}

    async def start(self) -> None:
        from scrapling.fetchers import AsyncFetcher  # noqa: F401 - fail early if missing

    async def stop(self) -> None:
        return None

    async def health(self) -> Health:
        url = self._health.get("url")
        if not url:
            return Health(True, "no health url")
        reply = await self.fetch(url, FetchOpts(timeout_s=10))
        expect = self._health.get("expect", "")
        ok = reply.status == "ok" and expect in reply.html
        return Health(ok, f"HTTP {reply.http_status}" if not ok else "")

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        from scrapling.core.utils import reset_logger, set_logger
        from scrapling.fetchers import AsyncFetcher

        start = time.monotonic()
        extra: dict[str, Any] = {"proxy": opts.proxy} if opts.proxy else {}
        jar = cookies_for(url, opts.cookies)
        if jar:
            extra["cookies"] = jar  # in memory only; never logged or returned
        token = set_logger(_QUIET)
        try:
            resp = await AsyncFetcher.get(
                url,
                impersonate="chrome",
                stealthy_headers=True,
                follow_redirects=opts.follow_redirects,
                timeout=opts.timeout_s,
                retries=1,
                **extra,
            )
        except Exception as exc:  # noqa: BLE001 - any transport failure is a failed step
            return EngineReply(
                "failed",
                None,
                url,
                error=type(exc).__name__,
                wall_s=time.monotonic() - start,
            )
        finally:
            reset_logger(token)
        status = int(getattr(resp, "status", 0) or 0)
        headers = getattr(resp, "headers", None) or {}
        ctype = str(headers.get("content-type", "") if hasattr(headers, "get") else "")
        body = getattr(resp, "body", b"") or b""
        final = str(getattr(resp, "url", url) or url)
        wall = time.monotonic() - start
        # Raw bytes when asked for (a document reader needs them whatever the type),
        # or when the type is not text.
        if "raw" in opts.want or (
            ctype and not ctype.startswith(("text/", "application/xhtml", "application/xml"))
        ):
            return EngineReply(
                reply_status(status),
                status,
                final,
                ctype,
                raw=bytes(body)[: opts.max_bytes],
                wall_s=wall,
            )
        html = (
            body.decode(getattr(resp, "encoding", None) or "utf-8", errors="replace")
            if isinstance(body, bytes)
            else str(body)
        )
        return EngineReply(
            reply_status(status), status, final, ctype or "text/html", html=html, wall_s=wall
        )


def cookies_for(url: str, cookies: list[dict[str, Any]] | None) -> dict[str, str]:
    """name -> value of the cookies whose domain covers url's host (a request sends
    only those, as a browser would)."""
    return {str(c["name"]): str(c.get("value", "")) for c in request_cookies(url, cookies)}


def reply_status(status: int) -> ReplyStatus:
    """The reply status for an HTTP code, the same for text and for raw bytes."""
    if status in (404, 410):
        return "not_found"
    if status in (401, 403, 429, 503):
        return "blocked"
    if status >= 400 or not status:
        return "failed"
    return "ok"
