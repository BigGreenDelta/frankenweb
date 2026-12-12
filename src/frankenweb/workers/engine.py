"""A worker engine as the core sees it: the engine roles, answered by a worker process.

The roles' arguments travel as JSON in a tools/call body (cookies included: a pipe,
never argv, env or a log) and the answer comes back as JSON. Every failure of the
worker (not up, crashed mid-call, timed out, a bad answer) becomes a failed
EngineReply for a fetch and a WorkerError for a search; neither ever blocks on a
worker that is not up.
"""

import asyncio
import dataclasses
import time
from typing import Any, get_args

from ..engines.base import (
    EngineContext,
    EngineReply,
    FetchOpts,
    Health,
    ReplyStatus,
    SearchHit,
    SearchQuery,
)
from .client import Worker, WorkerError, WorkerFrameTooLarge, WorkerSpec

STATUSES = frozenset(get_args(ReplyStatus))
CALL_GRACE_S = 10.0  # the worker enforces the fetch timeout; this covers its own overhead


def opts_json(opts: FetchOpts) -> dict[str, Any]:
    return {
        "timeout_s": opts.timeout_s,
        "proxy": opts.proxy,
        "max_bytes": opts.max_bytes,
        "want": sorted(opts.want),
        "wait": dataclasses.asdict(opts.wait) if opts.wait is not None else None,
        "cookies": opts.cookies,
    }


def reply_from_json(url: str, data: Any, wall_s: float) -> EngineReply:
    """Strict: a reply with a wrong field type is a failed reply, not a guess."""
    if not isinstance(data, dict):
        return EngineReply("failed", None, url, error="worker reply is not an object")
    status = data.get("status")
    http = data.get("http_status")
    texts = {k: data.get(k, "") for k in ("final_url", "content_type", "html", "markdown", "error")}
    if (
        not isinstance(status, str)
        or status not in STATUSES
        or not (http is None or (isinstance(http, int) and not isinstance(http, bool)))
        or not all(isinstance(v, str) for v in texts.values())
    ):
        return EngineReply("failed", None, url, error="worker reply has a bad field")
    return EngineReply(
        status,
        http,
        texts["final_url"] or url,
        content_type=texts["content_type"],
        html=texts["html"],
        markdown=texts["markdown"],
        error=texts["error"][:500],
        wall_s=wall_s,
    )


def hit_from_json(data: Any) -> SearchHit:
    if not isinstance(data, dict) or not isinstance(data.get("url"), str):
        raise WorkerError("worker search hit has no url")
    rank = data.get("rank", 0)
    return SearchHit(
        url=data["url"],
        title=str(data.get("title", "")),
        snippet=str(data.get("snippet", "")),
        engine=str(data.get("engine", "")),
        rank=rank if isinstance(rank, int) and not isinstance(rank, bool) else 0,
        published=str(data.get("published", "")),
    )


class WorkerEngine:
    """Fetcher and Searcher over a worker. Subclasses name the worker-side module."""

    MODULE = ""

    def __init__(self, ctx: EngineContext, worker: WorkerSpec | None = None) -> None:
        self.id = ctx.engine_id
        self.version = ctx.version
        spec = worker or WorkerSpec.from_dict(ctx.spec["worker"])
        if self.MODULE and spec.module != self.MODULE:
            raise ValueError(f"{self.id}: worker module must be {self.MODULE}")
        self.worker = Worker(spec)

    async def start(self) -> None:
        self.worker.start()  # returns at once; the supervisor thread starts the process

    async def stop(self) -> None:
        await asyncio.to_thread(self.worker.stop)

    async def health(self) -> Health:
        if self.worker.state != "up":
            return Health(False, self.worker.down_reason()[:300])
        try:
            answer = await self.worker.call("engine_health", {}, 30.0)
        except WorkerError as exc:
            return Health(False, str(exc)[:300])
        if not isinstance(answer, dict):
            return Health(False, "engine_health answer is not an object")
        return Health(answer.get("ok") is True, str(answer.get("detail", ""))[:300])

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        started = time.monotonic()
        try:
            data = await self.worker.call(
                "engine_fetch", {"url": url, **opts_json(opts)}, opts.timeout_s + CALL_GRACE_S
            )
        except WorkerFrameTooLarge:
            return EngineReply("too_large", None, url, wall_s=time.monotonic() - started)
        except WorkerError as exc:
            return EngineReply(
                "failed", None, url, error=str(exc)[:500], wall_s=time.monotonic() - started
            )
        return reply_from_json(url, data, time.monotonic() - started)

    async def search(self, q: SearchQuery) -> list[SearchHit]:
        data = await self.worker.call("engine_search", dataclasses.asdict(q))
        if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
            raise WorkerError("worker search answer has no hits")
        return [hit_from_json(h) for h in data["hits"]][: q.limit]
