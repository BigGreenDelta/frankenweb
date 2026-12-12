"""Scrapling's AsyncFetcher as the plain HTTP engine (curl_cffi with TLS impersonation)."""

import time
from typing import Any

from .base import EngineContext, EngineReply, FetchOpts, Health, ReplyStatus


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
        from scrapling.fetchers import AsyncFetcher

        start = time.monotonic()
        extra: dict[str, Any] = {"proxy": opts.proxy} if opts.proxy else {}
        try:
            resp = await AsyncFetcher.get(
                url,
                impersonate="chrome",
                stealthy_headers=True,
                follow_redirects=True,
                timeout=opts.timeout_s,
                retries=1,
                **extra,
            )
        except Exception as exc:  # noqa: BLE001 - any transport failure is a failed step
            return EngineReply(
                "failed",
                None,
                url,
                error=f"{type(exc).__name__}: {exc}"[:300],
                wall_s=time.monotonic() - start,
            )
        status = int(getattr(resp, "status", 0) or 0)
        headers = getattr(resp, "headers", None) or {}
        ctype = str(headers.get("content-type", "") if hasattr(headers, "get") else "")
        body = getattr(resp, "body", b"") or b""
        final = str(getattr(resp, "url", url) or url)
        wall = time.monotonic() - start
        # A truncated document could look like a parse failure and earn a paid retry.
        if len(body) > opts.max_bytes or (
            isinstance(body, str) and len(body.encode()) > opts.max_bytes
        ):
            outcome: ReplyStatus = "not_found" if status in (404, 410) else "too_large"
            return EngineReply(outcome, status, final, ctype, wall_s=wall)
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
                raw=body.encode() if isinstance(body, str) else bytes(body),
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


def reply_status(status: int) -> ReplyStatus:
    """The reply status for an HTTP code, the same for text and for raw bytes."""
    if status in (404, 410):
        return "not_found"
    if status in (401, 403, 429, 503):
        return "blocked"
    if status >= 400 or not status:
        return "failed"
    return "ok"
