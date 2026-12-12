"""One fixed case. Available on the live Unix socket and the private stage only."""

import asyncio
import hmac
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import cache, chains
from ..routes import reddit
from ..stats import Call, domain_of, tokens_est
from . import DEFAULT_BUDGET, Case, load
from .score import failures

if TYPE_CHECKING:
    from ..core import Core


def isolated(core: Core, case: Case) -> Core:
    """Share engines and pacing, never a spending decision or a cache entry."""
    routes = dict(core.routes)
    args = case.get("args", {})
    tool = case.get("tool", "crawl")
    if tool == "reddit_thread":
        routes[reddit.NAME] = reddit.RedditRoute(
            comment_limit=args["comment_limit"], max_depth=args["max_depth"]
        )
    elif tool == "reddit_posts":
        ref = f"{args['subreddit']}/{args['sort']}"
        if reddit.classify(case["url"]) != ("listing", ref):
            raise ValueError("listing arguments disagree with URL")
        routes[reddit.NAME] = reddit.RedditRoute(limit=args["limit"])
    slots = {key: s for key, s in core.slots.items() if s.cost == "free"}
    for engine in (core.main_content, core.converter):
        if engine and engine.id not in slots:
            raise ValueError("conversion engine must be free")
    return replace(
        core,
        guard=chains.DenyAll(),
        cache=None,
        health=dict(core.health),
        sessions=None if case.get("session", "none") == "none" else core.sessions,
        slots=slots,
        fetchers=[],
        routes=routes,
    )


async def probe(core: Core, case: Case, call: Call, attempts: list[chains.Attempt]) -> dict:
    url = case["url"]
    call.tool, call.domain = case.get("tool", "crawl"), domain_of(url)
    session = case.get("session", "none")
    shop = (
        case["kind"] in ("amazon-product", "aliexpress-product")
        or call.domain == "www.amazon.co.uk"
    )
    opts = chains.RequestOpts(
        fresh=True, session="" if session == "none" else session, stop_on_block=shop
    )
    reader = isolated(core, case)
    with ExitStack() as stack:
        if any(c["name"] == "paginates" for c in case["expect"].get("checks", [])):
            if not reader.chains or session != "none":
                raise ValueError("pagination requires a public case")
            folder = stack.enter_context(TemporaryDirectory(dir=core.paths.run))
            reader.cache = cache.Cache(Path(folder), reader.chains)
            stack.callback(reader.cache.close)
        async with asyncio.timeout(DEFAULT_BUDGET):
            env, res = await reader.fetch_envelope(url, DEFAULT_BUDGET, attempts, opts)
            bad = await asyncio.to_thread(failures, case, env, attempts, res.cache_ref)
    call.status, call.chars, call.tokens_est = (
        env.status,
        len(env.markdown),
        tokens_est(len(env.markdown), "json"),
    )
    if env.engine:
        call.winner, call.winner_version = env.engine.id, env.engine.version
        call.route = (
            env.engine.step.removeprefix("route:") if env.engine.step.startswith("route:") else ""
        )
    if call.tool.startswith("reddit_") and call.route != reddit.NAME:
        bad.append("winners")
    stop = None
    if shop and (env.status == "blocked" or any(a.outcome == "blocked" for a in attempts)):
        if case["kind"] == "aliexpress-product":
            stop = "aliexpress-slider"
        elif case["kind"] != "login-only" or "/ap/signin" not in env.final_url:
            stop = "amazon-soft-block"
    return {
        "generation": core.generation,
        "id": case["id"],
        "status": env.status,
        "wall_s": env.cost.wall_s,
        "failed": bad,
        "stop": stop,
    }


def case_route(core: Core, key: bytes | None = None) -> Route:
    async def run(request: Request) -> JSONResponse:
        started = time.monotonic()
        call = Call(
            tool="corpus",
            client="corpus",
            format="json",
            status="bad_request",
            generation=core.generation,
        )
        attempts: list[chains.Attempt] = []
        try:
            if key is not None and not hmac.compare_digest(
                request.headers.get("authorization", "").encode(), key
            ):
                return JSONResponse({}, 403)
            body = await request.json()
            corpus = load(core.paths.defaults)
            if (
                not isinstance(body, dict)
                or set(body) != {"id", "digest", "generation"}
                or body["digest"] != corpus.digest
                or body["generation"] != core.generation
                or body["id"] not in corpus.cases
            ):
                return JSONResponse({}, 400)
            call.status = "error"
            return JSONResponse(await probe(core, corpus.cases[body["id"]], call, attempts))
        except Exception:  # noqa: BLE001 - never return an exception, URL or page
            return JSONResponse({}, 500 if call.status != "bad_request" else 400)
        finally:
            call.wall_s = round(time.monotonic() - started, 3)
            call.engines_tried = [a.stats() for a in attempts]
            call.cost_class, call.credits = chains.total_cost(attempts)
            if core.recorder:
                core.recorder.record(call)

    return Route("/v0/corpus/case", run, methods=["POST"])
