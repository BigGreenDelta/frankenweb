"""The core child: engines of the live generation behind a small HTTP API.

Public port: GET /health, POST /v0/fetch.
core.sock (unix, inside the container only): the same plus /v0/status,
/v0/secrets and /v0/sessions. S2 puts the MCP server "web" on top.

Every call is rendered in the format the caller names and recorded as one
row in stats.sqlite, and logged as one JSON line (logs.py: domain only).

Core.fetch, in order (S2.3):

1. The session: RequestOpts.session, else the [[site]] rule's session.
2. Validate the current session and domain before accessing private entries.
3. Unless fresh, look for a live entry in the eligible cache partition.
4. The chain runs with the guard (guard.py), the pacer (pacing.py) and the cookies.
5. Unless a route vetoes caching, store the envelope before rendering, keyed by
   the session actually applied and the route variant. Omit per-request warnings.
"""

import argparse
import asyncio
import datetime as dt
import hashlib
import hmac
import importlib
import importlib.util
import json
import logging
import os
import re
import secrets as secrets_mod
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from typing import Any

from . import cache as cache_mod
from . import chains as chains_mod
from . import config, hardening, judge, logs, store
from . import guard as guard_mod
from . import routes as routes_mod
from .engines.base import EngineContext, PageWait, roles_of
from .envelope.types import ENVELOPE_SCHEMA_VERSION, Cost, EngineRef, Envelope
from .kinds import browsers
from .pacing import Pacer
from .paths import Paths, resolve
from .secrets import OpError, SessionLocked, TokenHolder
from .sessions import OpSessionStore, Session, SessionError, describe, refs_from
from .stats import Call, Recorder, domain_of, tokens_est

# S2.4 supplies these two modules together. Until installed, refuse all page
# requests before dispatch. A cursor must never degrade to a new fetch.
RENDERER = (
    importlib.import_module(".envelope.render", __package__)
    if importlib.util.find_spec("frankenweb.envelope.render")
    else None
)
CURSORS = importlib.import_module(".envelope.cursor", __package__) if RENDERER else None

LOG = logging.getLogger("frankenweb.core")
FORMATS = ("markdown", "json")
HEALTH_EVERY_S = 60.0
SWEEP_EVERY_S = 5.0  # how soon a cleared token empties the session memory
TIMEOUT_RANGE_S = (1.0, 120.0)
CLIENT_RE = re.compile(r"[a-z0-9._-]{1,40}")
SESSION_NAME_RE = chains_mod.SESSION_NAME_RE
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


def _clean_block(value: Any, clean: logs.CookieMask) -> Any:
    """Redact nested route data while preserving the block types."""
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return [_clean_block(v, clean) for v in value]
    if isinstance(value, dict):
        return {
            clean(k): "<secret>"
            if clean.matches(k, v) or (k == "value" and clean.matches(value.get("name"), v))
            else _clean_block(v, clean)
            for k, v in value.items()
        }
    if is_dataclass(value) and not isinstance(value, type):
        return replace(
            value,
            **{
                f.name: _clean_block(getattr(value, f.name), clean)
                for f in fields(value)
                if f.name != "type"
            },
        )
    return value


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
    browser_problem: str | None = None  # why browser engines stay off, or None
    cache: cache_mod.Cache | None = None
    sessions: OpSessionStore | None = None
    pacer: Pacer | None = None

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
        # Main-content conversion has no guarded invocation. Reject an explicit
        # paid selection and never choose one as an implicit fallback.
        if wanted in mains and wanted in core.paid_ids():
            raise chains_mod.ChainError(f"convert.main_content: {wanted} is paid or metered")
        core.main_content = mains.get(wanted) or next(
            (engine for eid, engine in mains.items() if eid not in core.paid_ids()), None
        )
        core.guard = guard_mod.make_guard(core.chains.guard, paths.data / "spend.sqlite")
        try:
            core.cache = cache_mod.Cache(paths.cache, core.chains)
        except Exception as exc:  # noqa: BLE001 - no cache is slower, not broken
            LOG.error("fetch cache unusable, running without it: %s", type(exc).__name__)
        refs = refs_from(
            {n: (c.ref, c.domains) for n, c in core.chains.sessions.items()},
            os.environ.get("SITE_SESSIONS", ""),
        )
        core.sessions = OpSessionStore(refs, tokens, watch=logs.REDACTOR)
        core.pacer = Pacer.from_chains(core.chains)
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

    def paid_ids(self) -> set[str]:
        return {eid for eid, s in self.slots.items() if s.cost in chains_mod.PAID_COSTS}

    async def check_health(self) -> None:
        # A health probe of a paid or metered engine could spend: never probed (Q4).
        paid = {id(self.slots[eid].engine) for eid in self.paid_ids()}
        for e in self.engines():
            if id(e) in paid:
                self.health[e.id] = {"ok": None, "detail": "paid: not probed", "at": time.time()}
                continue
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

    async def sweep_loop(self, every_s: float = SWEEP_EVERY_S) -> None:
        """Forget sessions once the token is cleared or their keep time is over."""
        while True:
            if self.sessions is not None:
                self.sessions.sweep()
            await asyncio.sleep(every_s)

    def runner(self, resolved: Session | SessionError | None = None) -> chains_mod.Runner:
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
            resolved=resolved,
            pacer=self.pacer,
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
        opts = opts or chains_mod.RequestOpts()
        plan = self.chains or chains_mod.http_only([f.id for f in self.fetchers])
        site = plan.site_for(url)
        wanted = opts.session or (site.session if site else "")
        notes: list[str] = []  # per-request warnings: never stored in the cache
        if self.sessions is not None:
            self.sessions.sweep()  # a cleared token: nothing read under it stays
        session = None
        read_error = None
        cookies = None
        if wanted:
            if self.sessions is None or not self.sessions.configured(wanted):
                notes.append(f"session {wanted} is not configured; fetched logged out")
            else:
                try:
                    session = await self.sessions.get(
                        wanted, fresh=opts.fresh and opts.cursor is None
                    )
                except SessionError as exc:
                    read_error = exc
                    notes.append("session locked" if exc.locked else str(exc))
                if session is not None:
                    if session.state != "logged_in":
                        notes.append(f"session {wanted} expired: {session.why}")
                    cookies = self.sessions.cookies_for(session, url)
        applied = session.cache_scope if session and cookies else ""
        # Prefer a signed-in sheet. Only reuse a generic fallback within the
        # same eligible scope and when the route did not veto caching.
        variants = ("session", "") if site and site.route and applied else ("",)
        keys = {v: cache_mod.make_key(url, applied, opts.ocr, opts.wait, v) for v in variants}

        def eligible() -> bool:
            return not applied or bool(session and self.sessions and self.sessions.current(session))

        if opts.cursor is not None:
            # A checksum protects against typos only. Authorize the key before
            # touching SQLite and check the returned session again after I/O.
            ref = opts.cursor.entry
            key = ref.partition(".")[0]
            if self.cache is None or key not in keys.values() or not eligible():
                raise cache_mod.EntryGone
            hit = self.cache.entry(ref, opts.cursor.cached_at)
            if not eligible():
                raise cache_mod.EntryGone
            variant = next(v for v, k in keys.items() if k == key)
            return self._from_cache(hit, notes, started, variant, url)
        if self.cache is not None and not opts.fresh:
            for variant, key in keys.items():
                hit = self.cache.get(key)
                if hit is not None and eligible():
                    try:
                        return self._from_cache(hit, notes, started, variant, url)
                    except cache_mod.EntryGone:
                        continue
        with logs.REDACTOR.protect(cookies or []) as clean:
            # Canonicalizing a product URL must never grant a route a session
            # that was out of scope for the requested URL and its redactor.
            resolved = session or read_error
            if wanted and resolved is None:
                resolved = SessionError("session unavailable for this request")
            elif session and session.state == "logged_in" and not cookies:
                resolved = SessionError("session outside the requested site")
            res = await self.runner(resolved).run(url, timeout_s, attempts, opts, cookies)
            # Sanitize engine-controlled fields before both serialization paths.
            url = clean(url)
            res.final_url = clean(res.final_url)
            res.title = clean(res.title)
            res.blocks = _clean_block(res.blocks, clean)
            res.content_type = clean(res.content_type)
            res.markdown = clean(res.markdown)
            res.warnings = [clean(w) for w in res.warnings]
            for attempt in res.attempts:
                attempt.reason = clean(attempt.reason)
        env = Envelope(
            url=url,
            final_url=res.final_url or url,
            status=res.status,
            title=res.title,
            content_type=res.content_type,
            fetched_at=dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            tiers_tried=res.tiers_tried,
            warnings=list(res.warnings),
            markdown=res.markdown,
            blocks=res.blocks,
            cost=Cost(res.cost_class, round(time.monotonic() - started, 3), res.credits),
        )
        if res.engine_id:
            env.engine = EngineRef(res.engine_id, res.engine_version, self.generation, res.step)
        env.chars_total = env.chars = len(env.markdown)
        out = asdict(env)
        out["cost"] = {
            "class": env.cost.cost_class,
            **{k: v for k, v in out["cost"].items() if k != "cost_class"},
        }
        if self.cache is not None and res.no_cache:
            for key in keys.values():
                self.cache.discard(key)
        elif self.cache is not None and eligible() and res.cache_variant in keys:
            # The whole envelope, before any cut or rendering, without this request's notes.
            stored = self.cache.put(keys[res.cache_variant], out)
            if stored is not None:
                res.cache_ref = stored.ref
                out["cached_at"], out["expires_at"] = stored.cached_at, stored.expires_at
        out["warnings"] = out["warnings"] + notes
        return out, res

    def _from_cache(
        self, hit: cache_mod.Hit, notes: list[str], started: float, variant: str, requested_url: str
    ) -> tuple[dict[str, Any], chains_mod.ChainResult]:
        out = dict(hit.envelope)
        if (
            type(out.get("schema_version")) is not int
            or out["schema_version"] != ENVELOPE_SCHEMA_VERSION
            or set(out) != set(Envelope.__dataclass_fields__)
            or out.get("status") not in cache_mod.CACHED_STATUSES
            or not isinstance(out.get("markdown"), str)
            or not isinstance(out.get("warnings"), list)
            or not isinstance(out.get("engine"), dict | None)
            or not isinstance(out.get("final_url"), str)
        ):
            raise cache_mod.EntryGone
        # A persistent entry may predate a route-only rule. Apply today's rule
        # to both ends of a redirect before serving either a hit or a cursor.
        engine = out.get("engine") or {}
        if self.chains:
            for url in (requested_url, out["final_url"]):
                try:
                    site = self.chains.site_for(url)
                except ValueError:
                    raise cache_mod.EntryGone from None
                if (
                    site
                    and site.chain == ()
                    and (not site.route or engine.get("step") != f"route:{site.route}")
                ):
                    raise cache_mod.EntryGone
        if RENDERER is not None:
            try:
                RENDERER.restore_cursor(out)
            except ValueError, TypeError, KeyError, OverflowError, RecursionError:
                raise cache_mod.EntryGone from None
        out["from_cache"] = True
        out["cached_at"], out["expires_at"] = hit.cached_at, hit.expires_at
        # What this call cost: nothing was fetched.
        out["cost"] = {
            "class": "free",
            "wall_s": round(time.monotonic() - started, 3),
            "credits": 0,
        }
        out["warnings"] = list(out.get("warnings") or []) + notes
        res = chains_mod.ChainResult(
            out.get("status", "error"),
            step=engine.get("step", ""),
            engine_id=engine.get("id", ""),
            engine_version=engine.get("version", ""),
            final_url=out.get("final_url", ""),
            content_type=out.get("content_type", ""),
            title=out.get("title", ""),
            markdown=out.get("markdown", ""),
            from_cache=True,
            cache_variant=variant,
            cache_ref=hit.ref,
            cache_age_s=round(hit.age_s, 3),
        )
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
            logs.fetch_line(
                LOG,
                tool=call.tool,
                domain=call.domain,
                status=call.status,
                engine=call.winner,
                cache=call.cache_hit,
                cache_age_s=call.cache_age_s,
                wall_s=call.wall_s,
                cost_class=call.cost_class,
                credits=call.credits,
            )

    def expired(call: Call) -> JSONResponse:
        call.status = "cursor_expired"
        return JSONResponse({"error": "cursor expired, ask again without cursor"}, status_code=410)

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
            opts = request_opts(body)
            render_opts = None
            if RENDERER is not None:
                try:
                    render_opts = RENDERER.parse_options(body)
                except RENDERER.InputError as exc:
                    raise InputError(str(exc)) from None
        except cache_mod.EntryGone:
            return expired(call)
        except InputError as exc:
            call.status = "bad_request"
            return JSONResponse({"error": str(exc)}, status_code=422)
        attempts: list[chains_mod.Attempt] = []
        try:
            return await _fetch_and_render(
                url, float(timeout), max_chars, formats, call, attempts, opts, render_opts
            )
        except cache_mod.EntryGone:
            return expired(call)
        except InputError as exc:
            call.status = "bad_request"
            return JSONResponse({"error": str(exc)}, status_code=422)
        except asyncio.CancelledError:
            # The runner settled any outstanding reservation before unwinding.
            call.status = "cancelled"
            call.engines_tried = [a.stats() for a in attempts]
            call.cost_class, call.credits = chains_mod.total_cost(attempts)
            raise
        except Exception as exc:
            # No exception message: it may carry the full URL with its query. The frames
            # and the type are enough to debug; the domain is in the stats row.
            frames = "".join(traceback.format_tb(exc.__traceback__))
            LOG.error("fetch failed inside the core: %s\n%s", type(exc).__name__, frames)
            call.status = "error"
            call.cost_class, call.credits = chains_mod.total_cost(attempts)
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
        render_opts: Any,
    ) -> JSONResponse:
        env, res = await core.fetch(url, timeout, attempts, opts)
        # Structured attempts, never parsed from the labels: no reason text reaches the DB.
        call.engines_tried = [a.stats() for a in res.attempts]
        call.cost_class, call.credits = res.cost_class, res.credits
        call.cache_hit, call.cache_age_s = res.from_cache, res.cache_age_s
        if env["engine"]:
            call.winner, call.winner_version = env["engine"]["id"], env["engine"]["version"]
        call.status = env["status"]
        if RENDERER is not None and CURSORS is not None:
            try:
                page = await asyncio.to_thread(
                    RENDERER.render, RENDERER.from_json(env), render_opts, entry=res.cache_ref
                )
            except CURSORS.CursorExpired:
                raise cache_mod.EntryGone from None
            except CURSORS.BadCursor as exc:
                raise InputError(str(exc)) from None
            call.chars = sum(len(b) for b in page.texts)
            call.tokens_est = page.tokens_est
            call.wall_s = env["cost"]["wall_s"]
            return JSONResponse({"blocks": page.texts, "formats": list(page.formats)})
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
                # Keep the admin probe useful without forwarding arbitrary stderr.
                detail = str(exc).lower()
                reason = "account check failed"
                if detail.startswith("op whoami failed:"):
                    reason = "op whoami failed"
                    if any(
                        s in detail
                        for s in (
                            "permission denied",
                            "operation not permitted",
                            "not owned",
                            "safely access",
                        )
                    ):
                        reason = "account check failed: permission denied"
                elif detail == "op whoami timed out":
                    reason = detail
                return JSONResponse({"sessions": "unlocked", "error": reason})

        async def sessions(_req: Request) -> JSONResponse:
            out = []
            if core.sessions is not None:
                # The core's store: counts, state and dates only, never a cookie.
                for name, entry in sorted(core.sessions.refs.items()):
                    item: dict[str, Any] = {"site": name, "ref": entry.ref}
                    try:
                        got = await core.sessions.get(name)
                        if got is not None:
                            item.update(readable=True, state=got.state)
                            item.update(describe(got.cookies, entry.spec))
                    except SessionError as exc:
                        item.update(readable=False, error=str(exc))
                    out.append(item)
                return JSONResponse({"sessions": out})
            for site, ref in configured_sessions().items():
                item = {"site": site, "ref": ref}
                try:
                    raw = await asyncio.to_thread(core.tokens.read, ref)
                    item.update(readable=True, **cookie_summary(raw))
                except SessionLocked, OpError:
                    item.update(readable=False, error="session read failed")
                out.append(item)
            return JSONResponse({"sessions": out})

        routes += [
            Route("/v0/status", status),
            Route("/v0/secrets", secrets),
            Route("/v0/sessions", sessions),
        ]
    return Starlette(routes=routes)


def request_opts(body: dict[str, Any]) -> chains_mod.RequestOpts:
    """fresh, session and ocr from a request body, strictly. No approver: an HTTP
    caller cannot answer a spending question (the MCP server asks its user, S2.5)."""
    fresh, ocr = body.get("fresh", False), body.get("ocr", False)
    if not isinstance(fresh, bool):
        raise InputError("fresh must be true or false")
    if not isinstance(ocr, bool):
        raise InputError("ocr must be true or false")
    session = body.get("session", "")
    if not isinstance(session, str) or (session and not SESSION_NAME_RE.fullmatch(session)):
        raise InputError("session must be a session name ([a-z0-9_-], up to 40 characters)")
    selector, ms = body.get("wait_for"), body.get("wait_ms", 0)
    if selector is not None and (not isinstance(selector, str) or not selector.strip()):
        raise InputError("wait_for must be a non-empty selector")
    if type(ms) is not int or ms < 0:
        raise InputError("wait_ms must be a non-negative integer")
    wait = PageWait(selector=selector, ms=ms) if selector or ms else None
    cursor = None
    if "cursor" in body:
        raw = body["cursor"]
        if not isinstance(raw, str) or not raw:
            raise InputError("cursor must be a non-empty string")
        if CURSORS is None:
            raise cache_mod.EntryGone
        try:
            cursor = CURSORS.decode(raw)
        except CURSORS.BadCursor as exc:
            raise InputError(str(exc)) from None
    return chains_mod.RequestOpts(session=session, fresh=fresh, ocr=ocr, wait=wait, cursor=cursor)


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
    sweep_task = asyncio.get_running_loop().create_task(core.sweep_loop())
    paths.run.mkdir(parents=True, exist_ok=True)
    paths.core_sock.unlink(missing_ok=True)
    public = uvicorn.Server(
        uvicorn.Config(
            make_app(core, admin=False),
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
            log_config=None,  # uvicorn's records go through logs.setup()'s handler
        )
    )
    admin = uvicorn.Server(
        uvicorn.Config(
            make_app(core, admin=True),
            uds=str(paths.core_sock),
            log_level="warning",
            access_log=False,
            log_config=None,
        )
    )
    LOG.info("core of generation %s on %s:%s", generation, host, port)
    try:
        await asyncio.gather(public.serve(), admin.serve())
    finally:
        health_task.cancel()
        sweep_task.cancel()
        recorder.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="frankenweb.core")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument("--generation", required=True)
    args = ap.parse_args(argv)
    hardening.no_dumps()  # the token lives in this process
    logs.setup(logging.INFO)  # JSON lines on stderr, scrubbed of session values
    asyncio.run(serve(resolve(), args.host, args.port, args.generation))
    return 0


if __name__ == "__main__":
    sys.exit(main())
