"""The core child: engines of the live generation behind a small HTTP API.

Public port: GET /health, POST /v0/fetch.
core.sock (unix, inside the container only): the same plus /v0/status,
/v0/secrets and /v0/sessions. S2 puts the MCP server "web" on top.

Every call is rendered in the format the caller names and recorded as one
row in stats.sqlite.
"""

import argparse
import asyncio
import datetime as dt
import hashlib
import hmac
import importlib
import json
import logging
import os
import re
import secrets as secrets_mod
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from typing import Any

from . import chains as chains_mod
from . import config, hardening, judge, store
from . import routes as routes_mod
from .engines.base import EngineContext, roles_of
from .envelope.types import Cost, EngineRef, Envelope
from .kinds import browsers
from .paths import Paths, resolve
from .secrets import OpError, SessionLocked, TokenHolder
from .stats import Call, Recorder, domain_of, tokens_est

LOG = logging.getLogger("frankenweb.core")
FORMATS = ("markdown", "json")
HEALTH_EVERY_S = 60.0
TIMEOUT_RANGE_S = (1.0, 120.0)
CLIENT_RE = re.compile(r"[a-z0-9._-]{1,40}")
# Per-process key: session ids are stored as a keyed hash, never as sent.
SESSION_KEY = secrets_mod.token_bytes(32)


def client_label(raw: str) -> str:
    """x-fw-client as a short token; anything else (an address, a host name) is dropped."""
    label = raw.strip().lower()
    return label if CLIENT_RE.fullmatch(label) else ("other" if label else "")


def session_label(raw: str) -> str:
    if not raw:
        return ""
    return hmac.new(SESSION_KEY, raw.encode(), hashlib.sha256).hexdigest()[:12]


FRONT_MATTER_KEYS = (
    "url",
    "final_url",
    "title",
    "status",
    "engine",
    "fetched_at",
    "chars",
    "chars_total",
    "truncated",
    "warnings",
)


class InputError(ValueError):
    pass


def parse_format(value: Any) -> list[str]:
    """Required: "markdown", "json", or both as a list. No default."""
    choices = 'format is required: "markdown", "json", or ["markdown", "json"]'
    if value is None:
        raise InputError(choices)
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items or any(i not in FORMATS for i in items):
        raise InputError(choices)
    return list(dict.fromkeys(items))


def cut(markdown: str, max_chars: int | None) -> tuple[str, bool]:
    """Cut at a block boundary (blank line) at or before max_chars."""
    if not max_chars or len(markdown) <= max_chars:
        return markdown, False
    head = markdown[:max_chars]
    at = head.rfind("\n\n")
    return (head[:at] if at > max_chars // 2 else head).rstrip() + "\n", True


def render(envelope: dict[str, Any], formats: list[str]) -> list[str]:
    blocks = []
    for f in formats:
        if f == "markdown":
            meta = {k: envelope.get(k) for k in FRONT_MATTER_KEYS}
            lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items()]
            blocks.append("\n".join(lines) + "\n---\n\n" + envelope.get("markdown", ""))
        else:
            blocks.append(json.dumps(envelope, ensure_ascii=False))
    return blocks


@dataclass
class Core:
    paths: Paths
    generation: str
    tokens: TokenHolder
    recorder: Recorder | None
    fetchers: list[Any] = field(default_factory=list)
    main_content: Any = None
    health: dict[str, dict] = field(default_factory=dict)
    chains: chains_mod.Chains | None = None
    # Every loaded engine by id, with its cost class; one engine may play several roles.
    slots: dict[str, chains_mod.Slot] = field(default_factory=dict)
    guard: chains_mod.Guard = field(default_factory=chains_mod.DenyAll)
    thresholds: judge.Thresholds = field(default_factory=judge.Thresholds)
    # ---- S2.2 site routes (frankenweb.routes) and the browser gate (PR 14) ----
    routes: dict[str, Any] = field(default_factory=dict)
    sessions: Any = None  # S2.3: the SessionStore routes read sessions from
    browser_problem: str | None = None  # why browser engines stay off, or None

    @classmethod
    def load(
        cls, paths: Paths, generation: str, tokens: TokenHolder, recorder: Recorder | None
    ) -> Core:
        core = cls(paths, generation, tokens, recorder)
        doc = store.resolved(paths, generation)
        # S2.2: before any engine module is imported, point Playwright and Patchright
        # at this generation's browsers (as root: through browser-node, as fw). A
        # problem keeps every browser engine unloaded.
        core.browser_problem = browsers.prepare_environ(doc)
        if core.browser_problem:
            LOG.warning("browser engines off: %s", core.browser_problem)
        # The cost class is not in resolved.json yet: read it from the config. An
        # engine the config does not know counts as paid, so only the guard runs it.
        cfg = config.load(paths)
        costs = {s.id: config.effective_cost(cfg.merged, s.id) or "paid" for s in cfg.specs()}
        mains: dict[str, Any] = {}
        for eid, e in sorted(doc["engines"].items()):
            if e.get("run_mode") != "inproc" or not e.get("entry"):
                continue
            mod_name, _, cls_name = e["entry"].partition(":")
            engine_cls = getattr(importlib.import_module(mod_name), cls_name)
            version = e["resolved"].split("==")[-1]
            engine = engine_cls(EngineContext(eid, version, e))
            roles = roles_of(engine)
            if "browser" in roles and core.browser_problem:
                core.health[eid] = {"ok": False, "detail": core.browser_problem, "at": time.time()}
                continue
            if "main_content" in roles:
                mains[eid] = engine
            if set(roles) - {"main_content"}:
                core.slots[eid] = chains_mod.Slot(engine, costs.get(eid, "paid"))
            if "fetcher" in roles:
                core.fetchers.append(engine)
        # Chains name [engines] ids only: a [browsers] entry is a binary, not a step.
        core.chains = chains_mod.load(
            paths,
            engine_ids={s.id for s in cfg.specs() if s.section == "engines"},
            browser_ids={s.id for s in cfg.specs() if s.section == "browsers"},
        )
        core.thresholds = judge.Thresholds.from_env()
        wanted = core.chains.main_content
        core.main_content = mains.get(wanted) or next(iter(mains.values()), None)
        core.routes = routes_mod.load()
        return core

    def engines(self) -> list[Any]:
        seen = {id(e.engine): e.engine for e in self.slots.values()}
        for e in [*self.fetchers, self.main_content]:
            if e is not None:
                seen.setdefault(id(e), e)
        return list(seen.values())

    async def start(self) -> None:
        for e in self.engines():
            await e.start()

    async def check_health(self) -> None:
        for e in self.engines():
            try:
                h = await e.health()
                self.health[e.id] = {"ok": h.ok, "detail": h.detail, "at": time.time()}
            except Exception as exc:  # noqa: BLE001
                self.health[e.id] = {"ok": False, "detail": type(exc).__name__, "at": time.time()}

    async def health_loop(self, every_s: float = HEALTH_EVERY_S) -> None:
        """Re-check every engine: one failed probe at boot must not disable it for good."""
        while True:
            await self.check_health()
            await asyncio.sleep(every_s)

    def runner(self) -> chains_mod.Runner:
        slots = dict(self.slots)
        for f in self.fetchers:
            # Core.load registers every fetcher with its configured cost; one that
            # came another way has no known cost and counts as paid.
            slots.setdefault(f.id, chains_mod.Slot(f))
        plan = self.chains or chains_mod.http_only([f.id for f in self.fetchers])
        return chains_mod.Runner(
            plan,
            slots,
            self.main_content,
            self.guard,
            self.health,
            self.thresholds,
            routes=self.routes,
            sessions=self.sessions,
        )

    async def fetch(
        self,
        url: str,
        timeout_s: float = 15.0,
        attempts: list[chains_mod.Attempt] | None = None,
        opts: chains_mod.RequestOpts | None = None,
    ) -> tuple[dict[str, Any], Any]:
        """(envelope as a JSON dict, the chain result) for one URL. attempts, when
        given, is filled as the chain runs, so the caller keeps them on an exception.
        opts: what the caller asked of this request (chains.RequestOpts)."""
        started = time.monotonic()
        res = await self.runner().run(url, timeout_s, attempts, opts)
        env = Envelope(
            url=url,
            final_url=res.final_url or url,
            status=res.status,
            title=res.title,
            content_type=res.content_type,
            fetched_at=dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            tiers_tried=res.tiers_tried,
            warnings=res.warnings + ([] if self.tokens.loaded else ["session locked"]),
            markdown=res.markdown,
            cost=Cost(res.cost_class, round(time.monotonic() - started, 3), res.credits),
        )
        if res.engine_id:
            env.engine = EngineRef(res.engine_id, res.engine_version, self.generation, res.step)
        env.chars_total = env.chars = len(env.markdown)
        env.blocks = list(res.blocks)  # S2.2: typed blocks from a site route
        out = asdict(env)
        out["cost"] = {
            "class": env.cost.cost_class,
            **{k: v for k, v in out["cost"].items() if k != "cost_class"},
        }
        return out, res


def make_app(core: Core, admin: bool):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def health(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "generation": core.generation})

    async def fetch(req: Request) -> JSONResponse:
        # One stats row for every request, bad ones included (status "bad_request").
        call = Call(
            tool="fetch",
            generation=core.generation,
            client=client_label(req.headers.get("x-fw-client", "")),
            session=session_label(req.headers.get("mcp-session-id", "")),
        )
        try:
            return await _fetch(req, call)
        finally:
            if core.recorder:
                for attempt in call.engines_tried:
                    step = attempt["step"]
                    if step.startswith("route:") and attempt["outcome"] != "skipped":
                        call.route = step.removeprefix("route:")
                        break
                core.recorder.record(call)

    async def _fetch(req: Request, call: Call) -> JSONResponse:
        try:
            body = await req.json()
        except json.JSONDecodeError, ValueError:
            call.status = "bad_request"
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        try:
            if not isinstance(body, dict):
                raise InputError("body must be a JSON object")
            url = body.get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                call.domain = domain_of(url)
            formats = parse_format(body.get("format"))
            call.format = "+".join(formats)
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                raise InputError("url must be an http(s) URL")
            ocr = body.get("ocr", False)
            if not isinstance(ocr, bool):
                raise InputError("ocr must be true or false")
            opts = chains_mod.RequestOpts(ocr=ocr)
            max_chars = body.get("max_chars")
            if max_chars is not None and (
                not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1
            ):
                raise InputError("max_chars must be a positive integer")
            timeout = body.get("timeout", 15)
            lo, hi = TIMEOUT_RANGE_S
            if (
                not isinstance(timeout, int | float)
                or isinstance(timeout, bool)
                or not lo <= timeout <= hi
            ):
                raise InputError(f"timeout must be a number of seconds from {lo:g} to {hi:g}")
        except InputError as exc:
            call.status = "bad_request"
            return JSONResponse({"error": str(exc)}, status_code=422)
        attempts: list[chains_mod.Attempt] = []
        try:
            return await _fetch_and_render(
                url, float(timeout), max_chars, formats, call, attempts, opts
            )
        except Exception as exc:
            # No exception message: it may carry the full URL with its query. The frames
            # and the type are enough to debug; the domain is in the stats row.
            frames = "".join(traceback.format_tb(exc.__traceback__))
            LOG.error("fetch failed inside the core: %s\n%s", type(exc).__name__, frames)
            call.status = "error"
            call.engines_tried = [a.stats() for a in attempts]  # the steps that did run
            return JSONResponse({"error": "internal error"}, status_code=500)

    async def _fetch_and_render(
        url: str,
        timeout: float,
        max_chars: int | None,
        formats: list[str],
        call: Call,
        attempts: list[chains_mod.Attempt],
        opts: chains_mod.RequestOpts,
    ) -> JSONResponse:
        env, res = await core.fetch(url, timeout, attempts, opts)
        # Structured attempts, never parsed from the labels: no reason text reaches the DB.
        call.engines_tried = [a.stats() for a in res.attempts]
        call.cost_class, call.credits = res.cost_class, res.credits
        if env["engine"]:
            call.winner, call.winner_version = env["engine"]["id"], env["engine"]["version"]
        call.status = env["status"]
        env["markdown"], env["truncated"] = cut(env["markdown"], max_chars)
        env["chars"] = len(env["markdown"])
        # The estimate covers the blocks as returned; it leaves out its own few digits.
        blocks = render(env, formats)
        env["tokens_est"] = sum(tokens_est(len(b), f) for b, f in zip(blocks, formats, strict=True))
        blocks = render(env, formats)
        call.chars = sum(len(b) for b in blocks)
        call.tokens_est = env["tokens_est"]
        call.wall_s = env["cost"]["wall_s"]
        return JSONResponse({"blocks": blocks, "formats": formats})

    routes = [Route("/health", health), Route("/v0/fetch", fetch, methods=["POST"])]

    if admin:

        async def status(_req: Request) -> JSONResponse:
            return JSONResponse(
                {
                    "generation": core.generation,
                    "fetchers": [e.id for e in core.fetchers],
                    "engines": {eid: roles_of(s.engine) for eid, s in core.slots.items()},
                    "main_content": core.main_content.id if core.main_content else None,
                    "health": core.health,
                    "sessions": "unlocked" if core.tokens.loaded else "locked",
                }
            )

        async def secrets(_req: Request) -> JSONResponse:
            try:
                who = await asyncio.to_thread(core.tokens.whoami)
                return JSONResponse({"sessions": "unlocked", "op_whoami": who})
            except SessionLocked as exc:
                return JSONResponse({"sessions": "locked", "error": str(exc)})
            except OpError as exc:
                return JSONResponse({"sessions": "unlocked", "error": str(exc)})

        async def sessions(_req: Request) -> JSONResponse:
            out = []
            for site, ref in configured_sessions().items():
                item: dict[str, Any] = {"site": site, "ref": ref}
                try:
                    raw = await asyncio.to_thread(core.tokens.read, ref)
                    item.update(readable=True, **cookie_summary(raw))
                except (SessionLocked, OpError) as exc:
                    item.update(readable=False, error=str(exc))
                out.append(item)
            return JSONResponse({"sessions": out})

        routes += [
            Route("/v0/status", status),
            Route("/v0/secrets", secrets),
            Route("/v0/sessions", sessions),
        ]
    return Starlette(routes=routes)


def configured_sessions() -> dict[str, str]:
    """SITE_SESSIONS: site=op://... pairs. The references are not secrets."""
    out = {}
    for part in os.environ.get("SITE_SESSIONS", "").replace(";", ",").split(","):
        name, sep, ref = part.partition("=")
        if sep and ref.strip().startswith("op://"):
            out[name.strip().lower()] = ref.strip()
    return out


def cookie_summary(raw: bytes) -> dict[str, Any]:
    """Counts only, never a value: how many cookies, on how many domains."""
    try:
        cookies = json.loads(raw).get("cookies", [])
    except json.JSONDecodeError, AttributeError:
        return {"cookies": 0, "note": "not a storage_state JSON"}
    return {"cookies": len(cookies), "domains": len({c.get("domain", "") for c in cookies})}


async def serve(paths: Paths, host: str, port: int, generation: str) -> None:
    import uvicorn

    tokens = TokenHolder()
    fd = os.environ.get("FW_TOKEN_FD")
    if fd:
        os.set_inheritable(int(fd), False)  # no child of the core may read later frames
        tokens.follow(int(fd))
    retention = int(os.environ.get("FW_STATS_RETENTION_DAYS", "180"))
    recorder = Recorder(paths.stats_db, retention)
    core = Core.load(paths, generation, tokens, recorder)
    await core.start()
    health_task = asyncio.get_running_loop().create_task(core.health_loop())
    paths.run.mkdir(parents=True, exist_ok=True)
    paths.core_sock.unlink(missing_ok=True)
    public = uvicorn.Server(
        uvicorn.Config(
            make_app(core, admin=False), host=host, port=port, log_level="warning", access_log=False
        )
    )
    admin = uvicorn.Server(
        uvicorn.Config(
            make_app(core, admin=True),
            uds=str(paths.core_sock),
            log_level="warning",
            access_log=False,
        )
    )
    LOG.info("core of generation %s on %s:%s", generation, host, port)
    try:
        await asyncio.gather(public.serve(), admin.serve())
    finally:
        health_task.cancel()
        recorder.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="frankenweb.core")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument("--generation", required=True)
    args = ap.parse_args(argv)
    hardening.no_dumps()  # the token lives in this process
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr
    )
    asyncio.run(serve(resolve(), args.host, args.port, args.generation))
    return 0


if __name__ == "__main__":
    sys.exit(main())
