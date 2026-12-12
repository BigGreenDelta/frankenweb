"""Worker side of the searxncrawl engine: runs in the searxncrawl group's venv.

It calls the pinned package's library API, never its MCP server or CLI (both load
~/.config/searxncrawl/.env and ./.env at import):

- crawler.crawl_page_async(url, timeout=...) for engine_fetch (Crawl4AI, headless
  Chromium through Playwright);
- crawler.search_orchestrator.search(...) for engine_search, SearXNG only. It reads
  SEARXNG_URL from the environment; the worker's allowlist passes that one name and
  no credential (SearXNG basic auth and You.com are not wired: their secrets would
  have to travel in a call body, and upstream reads them from the environment).

What this engine cannot honour it refuses instead of ignoring: a proxy (a direct
fetch would leak the real address) and cookies (upstream takes them only as a
storage_state file, and secrets never touch disk). A PageWait is a hint: upstream
always waits with its own content rule.

Imports: the standard library, host.py and the engine's own package only.
"""

import importlib.metadata
import time
from typing import Any

import crawler  # in the group venv only (pyproject: allowed-unresolved-imports)
from crawler import search_orchestrator

from .host import EngineError

NAME = "searxncrawl"
DEFAULT_TIMEOUT_S = 30.0
BLOCKED_CODES = {401, 403, 407, 429, 451}
GONE_CODES = {404, 410}


def info() -> dict[str, Any]:
    """Engine name, package version and roles."""
    return {
        "engine": NAME,
        "package": "searxncrawl",
        "version": importlib.metadata.version("searxncrawl"),
        "roles": ["fetcher", "searcher"],
    }


def health() -> dict[str, Any]:
    """Imports worked; which search providers are configured. No network."""
    providers = search_orchestrator.configured_providers()
    return {"ok": True, "detail": f"search providers: {', '.join(providers) or 'none'}"}


def _header(headers: Any, name: str) -> str:
    if not isinstance(headers, dict):
        return ""
    for k, v in headers.items():
        if str(k).lower() == name:
            return str(v)
    return ""


def _failed(url: str, error: str, started: float) -> dict[str, Any]:
    return {
        "status": "failed",
        "http_status": None,
        "final_url": url,
        "error": error,
        "wall_s": time.monotonic() - started,
    }


def reply_from_doc(url: str, doc: Any, max_bytes: int, started: float) -> dict[str, Any]:
    """A CrawledDocument as an engine reply (JSON)."""
    meta = doc.metadata if isinstance(doc.metadata, dict) else {}
    code = meta.get("status_code")
    http = code if isinstance(code, int) and not isinstance(code, bool) else None
    if http in GONE_CODES:
        status = "not_found"
    elif http in BLOCKED_CODES:
        status = "blocked"
    elif doc.status in ("success", "redirected") and (http is None or http < 400):
        status = "ok"
    else:
        status = "failed"
    error = "" if status == "ok" else (doc.error_message or (f"HTTP {http}" if http else "failed"))
    html, markdown = doc.html or "", doc.markdown or ""
    # A clipped page can look incomplete and trigger a paid retry. As for HTTP,
    # keep 404 and 410 terminal and discard both formats if either exceeds the cap.
    if any(len(text) > max_bytes or len(text.encode()) > max_bytes for text in (html, markdown)):
        html = markdown = ""
        if status != "not_found":
            status, error = "too_large", "response size limit"
    return {
        "status": status,
        "http_status": http,
        "final_url": doc.final_url or url,
        "content_type": _header(doc.headers, "content-type"),
        "html": html,
        "markdown": markdown,
        "error": str(error)[:500],
        "wall_s": time.monotonic() - started,
    }


async def fetch(args: dict[str, Any]) -> dict[str, Any]:
    """Crawl one page with Crawl4AI: HTML and Markdown."""
    started = time.monotonic()
    url = args.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise EngineError("engine_fetch needs an http(s) url")
    if args.get("proxy"):
        return _failed(url, "searxncrawl cannot use a proxy", started)
    if args.get("cookies"):
        return _failed(url, "searxncrawl cannot take cookies without a file", started)
    timeout = args.get("timeout_s") or DEFAULT_TIMEOUT_S
    max_bytes = args.get("max_bytes", 20_000_000)
    if not isinstance(timeout, int | float) or not isinstance(max_bytes, int):
        raise EngineError("timeout_s and max_bytes must be numbers")
    try:
        doc = await crawler.crawl_page_async(url, timeout=float(timeout))
    except TimeoutError:
        return _failed(url, f"timeout after {float(timeout):g} s", started)
    except Exception as exc:  # noqa: BLE001 - its message may carry the URL
        return _failed(url, f"crawl error: {type(exc).__name__}", started)
    return reply_from_doc(url, doc, max_bytes, started)


def hits_from_results(results: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "url": r.url,
            "title": r.title or "",
            "snippet": r.content or "",
            "engine": ",".join(r.providers or []),
            "rank": i,
            "published": r.publishedDate or "",
        }
        for i, r in enumerate(results, 1)
    ]


async def search(args: dict[str, Any]) -> dict[str, Any]:
    """Search SearXNG through searxncrawl's orchestrator."""
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise EngineError("engine_search needs a query")
    if "searxng" not in search_orchestrator.configured_providers():
        raise EngineError("no SearXNG configured (SEARXNG_URL)")
    limit = args.get("limit") or 10
    kwargs: dict[str, Any] = {"max_results": int(limit), "providers": ["searxng"]}
    if args.get("providers") and args["providers"] != ["searxng"]:
        raise EngineError("only SearXNG is available")
    if args.get("engines"):
        kwargs["engines"] = list(args["engines"])
    for key in ("safesearch", "pageno", "max_retries"):
        if key in args:
            kwargs[key] = args[key]
    if args.get("language"):
        kwargs["language"] = str(args["language"])
    if args.get("time_range"):
        kwargs["time_range"] = str(args["time_range"])
    if args.get("categories"):
        kwargs["categories"] = [str(c) for c in args["categories"]]
    try:
        results = await search_orchestrator.search(query, **kwargs)
    except search_orchestrator.SearchProviderError as exc:
        raise EngineError(str(exc)[:300]) from None  # upstream sanitises these
    return {"hits": hits_from_results(results)}
