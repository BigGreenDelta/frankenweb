"""One fixed case. Available on the live Unix socket and the private stage only."""

import asyncio
import hmac
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import cache, chains, config
from ..engines import reader
from ..engines.base import EngineReply
from ..envelope.types import EngineRef
from ..routes import reddit
from ..stats import Call, domain_of, tokens_est
from . import DEFAULT_BUDGET, Case, load
from .profile import Profile
from .proof import Challenge
from .score import failures

if TYPE_CHECKING:
    from ..core import Core


class UnsafeCost(BaseException):
    """Stop even inside optional route helpers which recover from ordinary exceptions."""

    def __init__(self, engine: str, credits: float = 0) -> None:
        self.engine = engine
        self.credits = credits


def checked_engine(
    engine: Any, unchanged: Callable[[], bool], profile: Profile | None = None
) -> SimpleNamespace:
    """Expose just the engine's actual roles. Check each reply before any fallback."""

    async def require_policy() -> None:
        try:
            valid = await asyncio.to_thread(unchanged)
        except OSError, ValueError:
            valid = False
        if not valid:
            raise UnsafeCost(engine.id)

    def checked(
        name: str,
        method: Callable[..., Awaitable[EngineReply]],
    ) -> Callable[..., Awaitable[EngineReply]]:
        async def call(*args: Any, **kwargs: Any) -> EngineReply:
            await require_policy()
            if profile and name == "run_page":
                url, opts, *rest = args
                args = (url, profile.watch(engine.id, url, opts), *rest)
            reply = await method(*args, **kwargs)
            if reply.credits != 0:
                raise UnsafeCost(engine.id, reply.credits)
            # A response can take minutes. Recheck before helpers and conversion.
            await require_policy()
            if profile and name == "run_page":
                profile.returned(reply)
            return reply

        return call

    view = SimpleNamespace(
        id=engine.id,
        version=engine.version,
        start=engine.start,
        stop=engine.stop,
        health=engine.health,
        caps=getattr(engine, "caps", ()),
    )
    for name in ("fetch", "run_page", "parse", "parse_until"):
        if method := getattr(engine, name, None):
            setattr(view, name, checked(name, method))
    if hasattr(engine, "parallel"):
        view.parallel = engine.parallel
    return view


def isolated(core: Core, case: Case, profile: Profile | None = None) -> Core:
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
    current = config.load(core.paths).merged

    def unchanged() -> bool:
        return config.load(core.paths).merged == current

    slots = {
        key: chains.Slot(checked_engine(s.engine, unchanged, profile), "free")
        for key, s in core.slots.items()
        if key in core.generation_free
        and s.cost == "free"
        and s.engine.id == key
        and config.effective_cost(current, key) == "free"
        and (key != "docling" or current["engines"][key]["version"] == f"=={s.engine.version}")
    }
    for engine in (core.main_content, core.converter):
        if engine is reader.DEFAULT:  # Built into the core, outside the generation lock.
            continue
        if engine and (engine.id not in slots or core.slots[engine.id].engine is not engine):
            raise ValueError("conversion engine must be free")
    return replace(
        core,
        guard=chains.DenyAll(),
        cache=None,
        health=dict(core.health),
        sessions=None,
        slots=slots,
        fetchers=[],
        routes=routes,
    )


async def probe(
    core: Core,
    case: Case,
    call: Call,
    attempts: list[chains.Attempt],
    challenge: Challenge | None = None,
    *,
    document_reader: Literal["docling", "firecrawl-local"] = "docling",
) -> dict:
    url = case["url"]
    call.tool, call.domain = case.get("tool", "crawl"), domain_of(url)
    session = case.get("session", "none")
    shop = (
        case["kind"] in ("amazon-product", "aliexpress-product")
        or call.domain == "www.amazon.co.uk"
    )
    opts = chains.RequestOpts(
        fresh=True,
        session="" if session == "none" else session,
        stop_on_block=shop,
        ocr=case.get("args", {}).get("ocr", False),
    )
    started = time.monotonic()
    profile = (
        Profile(session, url) if session != "none" or case["kind"] == "aliexpress-product" else None
    )
    reader = await asyncio.to_thread(isolated, core, case, profile)
    with ExitStack() as stack:
        if session != "none" and core.sessions:
            reader.sessions = core.sessions.isolated()
            stack.callback(reader.sessions.close)
            task = asyncio.current_task()
            loop = asyncio.get_running_loop()
            if task:

                def invalidate() -> None:
                    loop.call_soon_threadsafe(task.cancel)

                stack.callback(core.tokens.on_change(invalidate))
        if profile:
            profile.store = reader.sessions
        if any(c["name"] == "paginates" for c in case["expect"].get("checks", [])):
            if not reader.chains or session != "none":
                raise ValueError("pagination requires a public case")
            folder = stack.enter_context(TemporaryDirectory(dir=core.paths.run))
            reader.cache = cache.Cache(Path(folder), reader.chains)
            stack.callback(reader.cache.close)
        async with asyncio.timeout(DEFAULT_BUDGET):
            try:
                env, res = await reader.fetch_envelope(
                    url,
                    DEFAULT_BUDGET,
                    attempts,
                    opts,
                    on_session=profile.resolved if profile else None,
                )
            except UnsafeCost as spend:
                call.status = "error"
                attempts.append(
                    chains.Attempt(
                        "corpus",
                        spend.engine,
                        "error",
                        cost_class="paid" if spend.credits else "free",
                        credits=spend.credits,
                    )
                )
                denial = {
                    "generation": core.generation,
                    "id": case["id"],
                    "status": "error",
                    "wall_s": time.monotonic() - started,
                    "failed": ["cost"],
                    "stop": None,
                }
                return challenge.seal(denial, None, False) if challenge else denial
            # The endpoint always requires Docling. Only an in-process legacy
            # replay may select the previous reader. Never infer the expected
            # engine from the reply or downgrade it when a slot is missing.
            slot = reader.slots.get(document_reader)
            expected = EngineRef(
                document_reader, slot.engine.version if slot else "", core.generation, "docs"
            )
            bad = await asyncio.to_thread(
                failures, case, env, attempts, res.cache_ref, document_reader=expected
            )
            if case["kind"] in ("pdf", "arxiv-pdf", "docx") and "winners" not in bad:
                if (
                    res.status != "ok"
                    or res.from_cache
                    or res.engine_id != expected.id
                    or res.engine_version != expected.version
                    or res.step != expected.step
                    or res.attempts != attempts
                ):
                    bad.append("winners")
            verified = not profile or profile.valid(core.generation, env, res, attempts)
            if not verified:
                bad.append("profile")
            elif session != "none" and res.cache_variant != "session":
                # The route may lose its login signal after a verified application.
                if "whose-prices-line" not in bad:
                    bad.append("whose-prices-line")
    call.status, call.chars, call.tokens_est = (
        "error" if "profile" in bad else env.status,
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
    result = {
        "generation": core.generation,
        "id": case["id"],
        "status": call.status,
        "wall_s": env.cost.wall_s,
        "failed": bad,
        "stop": stop,
    }
    if not challenge:
        return result
    free = (
        chains.total_cost(attempts) == ("free", 0)
        and (env.cost.cost_class, env.cost.credits) == ("free", 0)
        and "cost" not in bad
    )
    return challenge.seal(result, session if verified and free else None, free)


def case_route(core: Core, key: bytes | None = None, *, instance: bytes | None = None) -> Route:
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
                request.headers.get("x-fw-corpus", "").encode(), key
            ):
                return JSONResponse({}, 403)
            body = await request.json()
            corpus = load(core.paths.defaults)
            if (
                not isinstance(body, dict)
                or set(body) != {"id", "digest", "generation", "nonce"}
                or not isinstance(body["nonce"], str)
                or not re.fullmatch("[0-9a-f]{64}", body["nonce"])
                or body["digest"] != corpus.digest
                or body["generation"] != core.generation
                or body["id"] not in corpus.cases
            ):
                return JSONResponse({}, 400)
            call.corpus_request_id = sha256(body["nonce"].encode("ascii")).hexdigest()
            call.status = "error"
            if not instance or len(instance) != 32:
                return JSONResponse({}, 503)
            challenge = Challenge(instance, body)
            result = await probe(core, corpus.cases[body["id"]], call, attempts, challenge)
            if (
                core.generation != body["generation"]
                or load(core.paths.defaults).digest != corpus.digest
            ):
                return JSONResponse({}, 409)
            return JSONResponse(result)
        except Exception:  # noqa: BLE001 - never return an exception, URL or page
            return JSONResponse({}, 500 if call.status != "bad_request" else 400)
        finally:
            call.wall_s = round(time.monotonic() - started, 3)
            call.engines_tried = [a.stats() for a in attempts]
            call.cost_class, call.credits = chains.total_cost(attempts)
            if core.recorder:
                core.recorder.record(call)

    return Route("/v0/corpus/case", run, methods=["POST"])
