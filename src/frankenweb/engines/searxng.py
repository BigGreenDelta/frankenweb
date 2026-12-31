"""SearXNG JSON search over the configured service boundary."""

import asyncio
import http.client
import json
import os
from contextlib import closing
from urllib.parse import urlencode, urlsplit

from .base import EngineContext, Health, SearchHit, SearchQuery

MAX_RESPONSE = 4 * 1024 * 1024


class UnresponsiveEngines(Exception):
    """SearXNG returned no hits and named failed engines."""


class Remote:
    caps = frozenset({"search"})

    def __init__(self, ctx: EngineContext) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        base = ctx.spec["base_url"]
        if base == "env:SEARXNG_URL":
            base = os.environ.get("SEARXNG_URL", "")
        self.url = urlsplit(base)
        if base and (
            self.url.scheme not in ("http", "https")
            or not self.url.hostname
            or self.url.username is not None
            or self.url.query
            or self.url.fragment
        ):
            raise ValueError("Expected a plain SearXNG service URL")

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True) if self.url.hostname else Health(False, "Set SEARXNG_URL")

    def request(self, data: str) -> list[dict]:
        connect = (
            http.client.HTTPSConnection
            if self.url.scheme == "https"
            else http.client.HTTPConnection
        )
        with closing(connect(self.url.hostname or "", self.url.port, timeout=10)) as conn:
            conn.request(
                "POST",
                self.url.path.rstrip("/") + "/search",
                data,
                {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            )
            response = conn.getresponse()
            if response.status in (502, 503, 504):
                raise ConnectionError
            if response.status != 200:
                raise ValueError("Search request refused")
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise ValueError("Search response too large")
            payload = json.loads(raw)
            rows = payload["results"]
            if not isinstance(rows, list):
                raise ValueError("Expected search results")
            if not rows:
                failed = [
                    entry[0]
                    for entry in payload.get("unresponsive_engines") or []
                    if isinstance(entry, list) and entry and isinstance(entry[0], str) and entry[0]
                ]
                if failed:
                    raise UnresponsiveEngines(", ".join(failed))
            return rows

    async def search(self, q: SearchQuery) -> list[SearchHit]:
        if not self.url.hostname or q.providers not in ((), ("searxng",)):
            raise ValueError("Expected a configured SearXNG provider")
        params = {
            "q": q.query,
            "format": "json",
            "language": q.language,
            "safesearch": str(q.safesearch),
            "pageno": str(q.pageno),
            "categories": ",".join(q.categories),
            "engines": ",".join(q.engines),
            "time_range": q.time_range,
        }
        data = urlencode({k: v for k, v in params.items() if v})
        attempts = max(1, q.max_retries)
        for retry in range(attempts):
            try:
                rows = await asyncio.to_thread(self.request, data)
                return [
                    SearchHit(
                        row["url"],
                        str(row.get("title") or ""),
                        str(row.get("content") or ""),
                        str(row.get("engine") or ""),
                        rank,
                        str(row.get("publishedDate") or ""),
                    )
                    for rank, row in enumerate(rows[: q.limit], 1)
                    if isinstance(row, dict) and isinstance(row.get("url"), str)
                ]
            except OSError, http.client.HTTPException:
                if retry + 1 == attempts:
                    raise
                await asyncio.sleep(min(2, 0.2 * 2**retry))
        return []
