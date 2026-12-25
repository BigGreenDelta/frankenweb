"""Scrapling's AsyncFetcher as the plain HTTP engine (curl_cffi with TLS impersonation)."""

import logging
import math
import time
from http.cookiejar import Cookie
from typing import Any, Literal
from urllib.parse import urlsplit

from ..payloads import cache_directives, public_variation
from .base import (
    Cookies,
    EngineContext,
    EngineReply,
    FetchOpts,
    Health,
    ReplyStatus,
    request_cookies,
)

# Scrapling logs complete URLs, including signed seller queries. Override its
# context-local logger for this call without changing other tasks' log levels.
_QUIET = logging.Logger("frankenweb.scrapling")
_QUIET.disabled = True


class HttpEngine:
    caps = frozenset({"static_http", "tls_impersonation", "raw_bytes", "public_payload"})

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
        if opts.public_address:
            return await self._public_payload(url, opts)
        from scrapling.core.utils import reset_logger, set_logger
        from scrapling.fetchers import AsyncFetcher

        start = time.monotonic()
        extra: dict[str, Any] = {"proxy": opts.proxy} if opts.proxy else {}
        if opts.headers:
            extra["headers"] = dict(opts.headers)
        scoped = request_cookies(url, opts.cookies)
        if scoped:
            extra["cookies"] = cookie_jar(scoped)  # in memory only; never logged or returned
        if opts.bearer_token:
            extra.setdefault("headers", {})["Authorization"] = f"Bearer {opts.bearer_token}"
        if opts.user_agent:
            extra.setdefault("headers", {})["User-Agent"] = opts.user_agent
        plain = bool(opts.user_agent) or opts.post_json is not None or opts.post_form is not None
        follow_redirects = opts.follow_redirects and not opts.bearer_token
        # Single-response raw downloads (seller text and OCR images) can
        # stop curl as soon as decoded chunks would exceed the byte budget.
        # Headers and one in-flight chunk still reach curl. Ordinary HTML
        # and redirect-following fetches use Scrapling's buffered response.
        download = "raw" in opts.want and not follow_redirects
        buffer = bytearray()
        oversized = False
        if download:
            from curl_cffi.curl import CURL_WRITEFUNC_ERROR

            def receive(chunk: bytes) -> int:
                nonlocal oversized
                if len(buffer) + len(chunk) > opts.max_bytes:
                    oversized = True
                    return CURL_WRITEFUNC_ERROR
                buffer.extend(chunk)
                return len(chunk)

            extra["content_callback"] = receive
        token = set_logger(_QUIET)
        try:
            if download and opts.max_bytes > FetchOpts.max_bytes:
                from curl_cffi import CurlOpt
                from curl_cffi.requests import AsyncSession

                # Scrapling's one-off session does not expose per-request curl
                # options. Set the transfer cap on the same underlying HTTP client.
                async with AsyncSession(
                    curl_options={CurlOpt.MAXFILESIZE_LARGE: opts.max_bytes}
                ) as client:
                    resp = await client.get(
                        url,
                        impersonate=None if plain else "chrome",
                        allow_redirects=False,
                        timeout=opts.timeout_s,
                        **extra,
                    )
                status = resp.status_code
            else:
                request = AsyncFetcher.get
                if opts.post_form is not None:
                    request = AsyncFetcher.post
                    extra["data"] = opts.post_form
                    extra.setdefault("headers", {}).setdefault("User-Agent", "frankenweb")
                elif opts.post_json is not None:
                    request = AsyncFetcher.post
                    extra["json"] = opts.post_json
                    extra.setdefault("headers", {}).setdefault("User-Agent", "frankenweb")
                resp = await request(
                    url,
                    impersonate=None if plain else "chrome",
                    stealthy_headers=not plain,
                    follow_redirects=follow_redirects,
                    timeout=opts.timeout_s,
                    retries=1,
                    **extra,
                )
                status = int(getattr(resp, "status", 0) or 0)
        except Exception as exc:  # noqa: BLE001 - any transport failure is a failed step
            from curl_cffi import CurlECode
            from curl_cffi.requests.exceptions import RequestException

            oversized = oversized or (
                isinstance(exc, RequestException) and exc.code == CurlECode.FILESIZE_EXCEEDED
            )
            length = None
            if oversized and isinstance(exc, RequestException) and exc.response is not None:
                value = exc.response.headers.get("content-length", "")
                if value.isascii() and value.isdecimal() and len(value) <= 20:
                    length = int(value)
            return EngineReply(
                "too_large" if oversized else "failed",
                None,
                url,
                error=type(exc).__name__,
                transport_failure=transport_failure(exc),
                wall_s=time.monotonic() - start,
                cut_document=None if oversized else cut_document(exc, bytes(buffer), url),
                content_length=length,
            )
        finally:
            reset_logger(token)
        headers = getattr(resp, "headers", None) or {}
        ctype = str(headers.get("content-type", "") if hasattr(headers, "get") else "")
        body = bytes(buffer) if download else getattr(resp, "body", b"") or b""
        final = str(getattr(resp, "url", url) or url)
        wall = time.monotonic() - start
        # A truncated document could look like a parse failure and earn a paid retry.
        if (
            oversized
            or len(body) > opts.max_bytes
            or (isinstance(body, str) and len(body.encode()) > opts.max_bytes)
        ):
            outcome: ReplyStatus = "not_found" if status in (404, 410) else "too_large"
            return EngineReply(outcome, status, final, ctype, wall_s=wall)
        # Raw bytes when asked for (a document reader needs them whatever the type),
        # or when the type is not text.
        if (
            "raw" in opts.want
            or (isinstance(body, bytes) and body.lstrip().startswith(b"%PDF-"))
            or (ctype and not ctype.startswith(("text/", "application/xhtml", "application/xml")))
        ):
            return EngineReply(
                reply_status(status),
                status,
                final,
                ctype,
                raw=body.encode() if isinstance(body, str) else bytes(body),
                wall_s=wall,
                redirect_to=str(headers.get("location", "")) if 300 <= status < 400 else "",
                content_disposition=str(headers.get("content-disposition", "")),
                cloudflare_challenge=headers.get("cf-mitigated", "").lower() == "challenge",
            )
        html = (
            body.decode(getattr(resp, "encoding", None) or "utf-8", errors="replace")
            if isinstance(body, bytes)
            else str(body)
        )
        return EngineReply(
            reply_status(status),
            status,
            final,
            ctype or "text/html",
            html=html,
            wall_s=wall,
            redirect_to=str(headers.get("location", "")) if 300 <= status < 400 else "",
            cloudflare_challenge=headers.get("cf-mitigated", "").lower() == "challenge",
        )

    async def _public_payload(self, url: str, opts: FetchOpts) -> EngineReply:
        """Use the same HTTP transport with redirects and proxy inheritance disabled."""
        from curl_cffi import CurlOpt
        from curl_cffi.curl import CURL_WRITEFUNC_ERROR
        from curl_cffi.requests import AsyncSession
        from curl_cffi.requests.exceptions import RequestException

        parts = urlsplit(url)
        port = 443 if parts.scheme == "https" else 80
        address = opts.public_address
        ip = f"[{address}]" if ":" in address else address
        pin = f"{parts.hostname}:{port}:{ip}".encode("ascii")
        body = bytearray()
        oversized = False

        def receive(chunk: bytes) -> int:
            nonlocal oversized
            if len(body) + len(chunk) > opts.max_bytes:
                oversized = True
                return CURL_WRITEFUNC_ERROR
            body.extend(chunk)
            return len(chunk)

        try:
            async with AsyncSession(
                trust_env=False, curl_options={CurlOpt.RESOLVE: [pin], CurlOpt.NOPROXY: b"*"}
            ) as client:
                response = await client.get(
                    url, allow_redirects=False, timeout=opts.timeout_s, content_callback=receive
                )
        except RequestException:
            return EngineReply("too_large" if oversized else "failed", None, url)
        status = response.status_code
        headers = response.headers
        media = headers.get("content-type", "")
        # This selected payload is read once and its bytes are never cached.
        public = (
            status == 200
            and "private" not in cache_directives(headers.get("cache-control", ""))
            and public_variation(headers.get("vary", ""))
            and "set-cookie" not in headers
        )
        return EngineReply(
            reply_status(status),
            status,
            str(response.url),
            media,
            raw=bytes(body) if public else None,
            public=public,
        )


# A successful status whose response carries a body. 204 and 205 carry none.
BODY_STATUSES = frozenset(range(200, 300)) - {204, 205}


def transport_failure(exc: Exception) -> str:
    from curl_cffi import CurlECode
    from curl_cffi.requests.exceptions import RequestException

    if isinstance(exc, RequestException):
        return {
            CurlECode.COULDNT_RESOLVE_HOST: "DNS lookup failed",
            CurlECode.COULDNT_RESOLVE_PROXY: "proxy DNS lookup failed",
            CurlECode.COULDNT_CONNECT: "connection failed",
            CurlECode.OPERATION_TIMEDOUT: "request timed out",
            CurlECode.SSL_CONNECT_ERROR: "TLS handshake failed",
            CurlECode.PEER_FAILED_VERIFICATION: "TLS certificate verification failed",
            CurlECode.TOO_MANY_REDIRECTS: "redirect limit exceeded",
        }.get(exc.code, type(exc).__name__)
    return type(exc).__name__


def cut_document(exc: Exception, received: bytes, url: str) -> Literal["pdf", "office"] | None:
    """The document kind of a transfer that timed out after a successful final
    response with a body (200, 203 or 206, for example), or None.

    curl keeps the final response's headers and the bytes received so far on its
    timeout error. Only the media type and the first bytes are read, each enough on
    its own to name the kind; the cut body itself is never returned. The media type
    is matched without its parameters, so a page whose parameters mention a document
    stays a page. received holds the bytes of a raw download, which bypass the
    response buffer. A redirect or an error status is a plain timeout.
    """
    from curl_cffi.requests.exceptions import Timeout

    from ..judge import SNIFF_BYTES, media_kind, signature_kind

    resp = getattr(exc, "response", None)
    if not isinstance(exc, Timeout) or resp is None:
        return None
    try:
        if int(getattr(resp, "status_code", 0) or 0) not in BODY_STATUSES:
            return None
        headers = getattr(resp, "headers", None) or {}
        ctype = str(headers.get("content-type", "") or "")
        head = received or bytes(getattr(resp, "content", b"") or b"")
        final = str(getattr(resp, "url", "") or url)
        return media_kind(ctype) or signature_kind(head[:SNIFF_BYTES], final)
    except Exception:  # noqa: BLE001 - unreadable evidence is a plain timeout
        return None


def cookie_jar(cookies: Cookies) -> Any:
    """A session's cookies as a curl_cffi jar, each bound to its own domain and path, so
    curl sends a cookie only to the hosts it belongs to (redirects included)."""
    from curl_cffi.requests import Cookies as Jar

    jar = Jar()
    now = time.time()
    for c in cookies:
        name, value = c.get("name"), c.get("value")
        domain, path = c.get("domain"), c.get("path", "/")
        secure = c.get("secure", False)
        expires = c.get("expires", -1)
        # curl imports tab-separated cookie records. Never let a malformed
        # field inject another record, or a blank domain pick the request host.
        if not all(
            isinstance(s, str) and not any(ch in s for ch in "\r\n\t\0")
            for s in (name, value, domain, path)
        ):
            continue
        if not name or not domain or not path.startswith("/") or type(secure) is not bool:
            continue
        if (
            type(expires) not in (int, float)
            or not math.isfinite(expires)
            or (expires != -1 and expires <= now)
        ):
            continue
        dotted = domain.startswith(".")
        if name.startswith(("__Secure-", "__Host-")) and not secure:
            continue
        if name.startswith("__Host-") and (dotted or path != "/"):
            continue
        # Cookies.set broadens every domain and clears __Host- domains.
        # Preserve the original origin and expiry for curl's redirect checks.
        jar.jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=dotted,
                domain_initial_dot=dotted,
                path=path,
                path_specified=True,
                secure=secure,
                # curl treats this field as the last valid whole second.
                # Round down so it cannot send a cookie after its deadline.
                expires=None if expires == -1 else int(expires) - 1,
                discard=expires == -1,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": ""} if c.get("httpOnly") else {},
            )
        )
    return jar


def reply_status(status: int) -> ReplyStatus:
    """The reply status for an HTTP code, the same for text and for raw bytes."""
    if status in (404, 410):
        return "not_found"
    if status in (401, 403, 429, 503):
        return "blocked"
    if status >= 400 or not status:
        return "failed"
    return "ok"
