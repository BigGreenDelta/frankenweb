"""Firecrawl Local as the docs step: PDF and Office documents read on this machine.

Firecrawl Local (AGPL-3.0) runs as a separate server process, started only through
its entrypoint (engines/firecrawl-local/entrypoint.sh: cloud hand-off off, no API
key, 127.0.0.1). This adapter is MIT code in the core: it never imports, links or
starts the binary, and talks to it over loopback HTTP only.

Firecrawl Local reads documents by URL (its /v2/parse is a cloud route), so the
adapter is a Fetcher: on the docs step it asks /v2/scrape for the URL and keeps the
result only when Firecrawl Local parsed it as a document. It has no OCR: a PDF that
is mostly scanned images is a failed step. The default document chain ends here.

It must never reach Firecrawl cloud:

- the base URL is a literal loopback address (127.0.0.1 or ::1) with a port, else
  the engine stays off;
- it calls only GET /health, OPTIONS /v2/search and POST /v2/scrape, with no
  Authorization header and no proxy (the stdlib client reads no proxy variables);
- before the first scrape, and again once a minute, OPTIONS /v2/search must answer
  501 CLOUD_ONLY, which Firecrawl Local answers itself only with the cloud hand-off
  off; /health must name firecrawl-local. Anything else: no scrape;
- a result marked blocked is a blocked step, never retried elsewhere.

Every call has one total deadline (the probes PROBE_TIMEOUT_S, a scrape the
request's timeout_s + 5): a watchdog shuts the socket when it passes, so a server
that drips one byte at a time cannot hold a caller longer.

Spec (engines.toml / resolved.json): base_url = "http://127.0.0.1:<port>", or
run.port. A server engine is started by the supervisor (not in this module).
"""

import asyncio
import http.client
import ipaddress
import json
import logging
import re
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .base import EngineContext, EngineReply, FetchOpts, Health

LOG = logging.getLogger("frankenweb.engines.firecrawl_local")

DOCUMENT_ENGINES = ("local-pdf", "local-document")
MIN_PDF_CHARS_PER_PAGE = 100  # less text per page than this: mostly images
UP_TTL_S = 60.0  # a passed cloud check is trusted this long
DOWN_TTL_S = 30.0  # a failed one this long
PROBE_TIMEOUT_S = 3.0
MAX_ANSWER = 64 * 1024 * 1024
CHUNK = 64 * 1024
SCRAPE_SLACK_S = 5.0  # a scrape may take the page timeout plus this, in total
_SCANNED = re.compile(r"(\d+) page\(s\) of this PDF are scanned images")


def loopback_base(spec: dict[str, Any]) -> tuple[str, int] | None:
    """(host, port) for a literal loopback base, else None."""
    base = spec.get("base_url")
    if not base:
        port = (spec.get("run") or {}).get("port")
        base = f"http://127.0.0.1:{port}" if port else ""
    if not isinstance(base, str):
        return None
    try:
        parts = urlsplit(base)
        port = parts.port
        host = ipaddress.ip_address((parts.hostname or "").strip("[]"))
    except ValueError:
        return None
    if parts.scheme != "http" or not host.is_loopback or not port:
        return None
    if parts.path not in ("", "/") or parts.query or parts.username or parts.password:
        return None
    return str(host), port


@dataclass
class Answer:
    status: int
    body: bytes
    too_large: bool = False

    def json(self) -> dict[str, Any]:
        try:
            data = json.loads(self.body)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


def judge_probe(health: Answer | None, options: Answer | None) -> tuple[str, str]:
    """("up" | "down" | "refused", why) from the two probe answers."""
    if health is None:
        return "down", "not running"
    if health.status != 200 or health.json().get("engine") != "firecrawl-local":
        return "refused", f"HTTP {health.status} from /health is not Firecrawl Local"
    if options is None:
        return "down", "no answer to the cloud check"
    code = options.json().get("code")
    if options.status == 501 and code == "CLOUD_ONLY":
        return "up", "cloud hand-off off"
    return "refused", f"its cloud hand-off is on (cloud check answered {options.status} {code})"


class FirecrawlLocal:
    caps = frozenset({"pdf", "office_docs"})

    def __init__(
        self,
        ctx: EngineContext,
        clock: Callable[[], float] = time.monotonic,
        *,
        current: Callable[[], bool] | None = None,
    ) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        self.base = loopback_base(ctx.spec)
        self.clock = clock
        self.current = current
        self._state = ("unknown", "", 0.0)  # status, why, when
        self._probe_lock: asyncio.Lock | None = None

    async def start(self) -> None:
        if self.base is None:
            LOG.error("%s: base_url is not a plain http loopback address; engine off", self.id)

    async def stop(self) -> None:
        return None

    # ---- transport: loopback only, no proxy, no Authorization

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float
    ) -> Answer:
        """One call, done within `timeout` seconds in total or TimeoutError."""
        if self.base is None:
            raise ConnectionRefusedError("no loopback base")
        host, port = self.base
        deadline = time.monotonic() + timeout
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        watchdog: threading.Timer | None = None
        try:
            conn.connect()  # bounded by the socket timeout; the watchdog needs the socket
            # A cached probe cannot authorize a replacement on a recycled port.
            if self.current is not None and not self.current():
                raise ConnectionRefusedError("document server stopped")
            # With Connection: close, getresponse() clears conn.sock and leaves
            # the response reading from the original socket.
            watchdog = threading.Timer(max(deadline - time.monotonic(), 0.0), _cut, (conn.sock,))
            watchdog.daemon = True
            watchdog.start()
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Accept": "application/json"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            chunks: list[bytes] = []
            left = MAX_ANSWER + 1  # distinguish an exact fit from a clipped JSON answer
            while left > 0:
                if time.monotonic() >= deadline:
                    raise TimeoutError("firecrawl-local deadline passed")
                chunk = resp.read1(min(CHUNK, left))
                if not chunk:
                    break
                chunks.append(chunk)
                left -= len(chunk)
            if time.monotonic() >= deadline:
                raise TimeoutError("firecrawl-local deadline passed")
            if not left:
                return Answer(resp.status, b"", too_large=True)
            return Answer(resp.status, b"".join(chunks))
        except (OSError, http.client.HTTPException) as exc:
            if time.monotonic() >= deadline:  # the watchdog cut it
                raise TimeoutError("firecrawl-local deadline passed") from exc
            raise
        finally:
            if watchdog is not None:
                watchdog.cancel()
            conn.close()

    async def _call(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float
    ) -> Answer:
        # The thread cannot be cancelled; the watchdog ends it. wait_for makes sure the
        # caller is back on time even if the thread lingers.
        return await asyncio.wait_for(
            asyncio.to_thread(self._request, method, path, body, timeout), timeout
        )

    # ---- the cloud check

    async def _probe(self) -> tuple[str, str]:
        try:
            health = await self._call("GET", "/health", None, PROBE_TIMEOUT_S)
        except OSError, http.client.HTTPException:
            return judge_probe(None, None)
        try:
            options = await self._call("OPTIONS", "/v2/search", None, PROBE_TIMEOUT_S)
        except OSError, http.client.HTTPException:
            options = None
        status, why = judge_probe(health, options)
        if status == "up" and health.json().get("version") != self.version:
            return "refused", "unexpected firecrawl-local version"
        return status, why

    async def ready(self) -> str | None:
        """None when the service may be used, else why not."""
        if self.base is None:
            return "base_url is not a loopback address"
        status, why, at = self._state
        age = self.clock() - at
        if status == "up" and age < UP_TTL_S:
            return None
        if status in ("down", "refused") and age < DOWN_TTL_S:
            return why
        if self._probe_lock is None:
            self._probe_lock = asyncio.Lock()
        async with self._probe_lock:
            if self._state[2] != at:  # another caller probed meanwhile
                return None if self._state[0] == "up" else self._state[1]
            status, why = await self._probe()
            if status != self._state[0] and status == "refused":
                LOG.error("%s refused: %s", self.id, why)
            self._state = (status, why, self.clock())
        return None if status == "up" else why

    async def health(self) -> Health:
        self._state = ("unknown", "", 0.0)  # a health check always probes
        why = await self.ready()
        return Health(why is None, why or "cloud hand-off off")

    # ---- the docs step

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        started = self.clock()

        def failed(error: str, status: Any = "failed", code: int | None = None) -> EngineReply:
            return EngineReply(status, code, url, error=error[:300], wall_s=self.clock() - started)

        budget = opts.timeout_s + SCRAPE_SLACK_S
        deadline = time.monotonic() + budget
        try:
            why = await asyncio.wait_for(self.ready(), budget)
            if why is not None:
                return failed(f"firecrawl-local unavailable: {why}")
            body = {"url": url, "formats": ["markdown"], "timeout": int(opts.timeout_s * 1000)}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            answer = await self._call("POST", "/v2/scrape", body, remaining)
        except (ConnectionError, http.client.HTTPException) as exc:
            # not running, or not speaking HTTP: probe again only after DOWN_TTL_S
            self._state = ("down", f"not running ({type(exc).__name__})", self.clock())
            return failed(f"firecrawl-local: {type(exc).__name__}")
        except OSError as exc:  # TimeoutError included
            return failed(f"firecrawl-local: {type(exc).__name__}")
        return self.reply(url, answer, opts, wall=self.clock() - started)

    def reply(self, url: str, answer: Answer, opts: FetchOpts, wall: float) -> EngineReply:
        """The docs step accepts only what Firecrawl Local parsed as a document."""
        if answer.too_large:
            return EngineReply("too_large", None, url, wall_s=wall)
        top = answer.json()
        if answer.status != 200 or not top.get("success"):
            code = top.get("code") or top.get("error") or ""
            return EngineReply(
                "failed",
                None,
                url,
                error=f"firecrawl-local HTTP {answer.status} {code}"[:300],
                wall_s=wall,
            )
        data = _dict(top.get("data"))
        meta = _dict(data.get("metadata"))
        markdown = data.get("markdown")
        markdown = markdown if isinstance(markdown, str) else ""
        status = meta.get("statusCode") if isinstance(meta.get("statusCode"), int) else None
        final = str(meta.get("url") or meta.get("sourceURL") or url)
        ctype = str(meta.get("contentType") or "")
        if status in (404, 410):
            return EngineReply("not_found", status, final, ctype, wall_s=wall)
        if len(markdown) > opts.max_bytes or len(markdown.encode()) > opts.max_bytes:
            return EngineReply("too_large", status, final, ctype, wall_s=wall)
        if data.get("blocked"):
            return EngineReply("blocked", status, final, ctype, error="blocked", wall_s=wall)
        if status is not None and status >= 400:
            kind: Any = "blocked" if status in (401, 403, 429, 503) else "failed"
            return EngineReply(kind, status, final, ctype, error=f"HTTP {status}", wall_s=wall)
        if "raw" in opts.want:
            problem = document_problem(data, meta, markdown)
            if problem is not None:
                return EngineReply("failed", status, final, ctype, error=problem, wall_s=wall)
        return EngineReply("ok", status or 200, final, ctype, markdown=markdown, wall_s=wall)


def _cut(sock: socket.socket | None) -> None:
    """The watchdog: end any read or write still blocked on this connection."""
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _visible(text: str) -> int:
    return sum(1 for c in text if not c.isspace())


def _short_pdf_text(markdown: str) -> bool:
    """0.1.1 also flags sparse text-only pages as scans, sometimes joining lines.

    Look for a short form with several words or a two-word heading. This
    evidence is weaker than a complete text layer. Reject visible signs of
    omitted content and page labels even when they have enough words.
    """
    text = markdown.strip()
    if any(marker in text for marker in ("![", "<", ">", "[", "]", "\ufffd", "…", "...")):
        return False
    if re.search(r"(?i)\b(?:page|p\.)\s*\d", text):
        return False
    words = re.findall(r"[^\W\d_]+", text)
    if sum(len(word) >= 3 for word in words) >= 3:
        return True
    return (
        len(words) == 2
        and all(len(word) >= 3 for word in words)
        and re.fullmatch(r"#{1,6} +[^\n]+", text) is not None
    )


def document_problem(data: dict[str, Any], meta: dict[str, Any], markdown: str) -> str | None:
    """None when Firecrawl Local read a document with text, else why not.

    Documents have no page-length minimum: a one-page form is the whole document. A
    PDF whose pages are mostly scanned images (no OCR here) is not readable.
    """
    engine = str(meta.get("engine") or "")
    if engine not in DOCUMENT_ENGINES:
        return f"not a document (engine {engine or 'unknown'})"
    pages = meta.get("numPages") if isinstance(meta.get("numPages"), int) else None
    found = _SCANNED.search(str(data.get("warning") or ""))
    scanned = int(found.group(1)) if found else 0
    chars = _visible(markdown)
    if chars == 0:
        return "no text in the document"
    if engine == "local-pdf" and pages and scanned * 2 >= pages:
        if not (pages == scanned == 1 and _short_pdf_text(markdown)):
            return f"scanned PDF ({scanned} of {pages} pages are images, no OCR here)"
    if engine == "local-pdf" and pages and pages > 1 and chars < MIN_PDF_CHARS_PER_PAGE * pages:
        return f"little text ({chars} chars over {pages} pages), probably scanned"
    return None
