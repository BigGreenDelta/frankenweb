"""The core child: engines of the live generation behind a small HTTP API.

Public port: GET /health, POST /v0/fetch and MCP at /mcp.
core.sock (unix, inside the container only): health, fetch, /v0/status,
/v0/secrets and /v0/sessions.

Every call is rendered in the format the caller names and recorded as one
row in stats.sqlite, and logged as one JSON line (logs.py: domain only).

Core.fetch, in order (S2.3):

1. The session: RequestOpts.session, else the [[site]] rule's session.
2. Validate the current session and domain before accessing private entries.
3. Resolve a cursor only from its exact eligible entry, even with fresh.
   Without a cursor, look for a live entry unless fresh.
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
import json
import logging
import math
import os
import re
import secrets as secrets_mod
import signal
import sys
import time
import traceback
from collections.abc import Callable, Generator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Any
from weakref import ref as weakref

from . import cache as cache_mod
from . import chains as chains_mod
from . import config, documents, extraction, hardening, judge, logs, payloads, store
from . import guard as guard_mod
from . import routes as routes_mod
from .corpus import proof
from .engines.base import EngineContext, PageWait, roles_of
from .envelope import cursor as cursor_mod
from .envelope.render import InputError, RenderOpts, parse_options, render, restore_cursor, to_json
from .envelope.tokens import utf8
from .envelope.types import Cost, EngineRef, Envelope, PayloadProvenance, Price, Table
from .kinds import browsers, cargo
from .mcp.access import FD, AccessKey
from .pacing import Pacer
from .paths import Paths, resolve
from .routes.ebay import LOGIN_HINT
from .secrets import OpError, SessionLocked, TokenHolder
from .sessions import OpSessionStore, Session, SessionError, SessionUnknown, describe, refs_from
from .stats import Call, Recorder, domain_of

LOG = logging.getLogger("frankenweb.core")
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


def payload_session_prefix(sid: str) -> str:
    return "mcp:" + (session_label(sid) or "stateless") + ":"


def _ebay_api_answer(step: str, variant: str, status: str) -> bool:
    # The eBay browser route marks its successful answers as signed-in pages.
    return step == "route:ebay" and variant != "session" and status in {"ok", "partial"}


def _clean_block(
    value: Any, clean: Callable[[str], str], cookie_mask: logs.CookieMask | None = None
) -> Any:
    """Redact nested route data while preserving the block types. A number that JSON
    cannot hold (NaN, infinity) is no value, and a price with one is no price."""
    if isinstance(clean, logs.CookieMask):
        cookie_mask = clean
    if isinstance(value, str):
        return clean(value)
    number = value.amount if isinstance(value, Price) else value
    if isinstance(number, float) and not math.isfinite(number):
        return None
    if isinstance(value, list):
        return [_clean_block(v, clean, cookie_mask) for v in value]
    if isinstance(value, dict):
        return {
            clean(k): "<secret>"
            if cookie_mask
            and (
                cookie_mask.matches(k, v)
                or (k == "value" and cookie_mask.matches(value.get("name"), v))
            )
            else _clean_block(v, clean, cookie_mask)
            for k, v in value.items()
        }
    if is_dataclass(value) and not isinstance(value, type):
        return replace(
            value,
            **{
                f.name: _clean_block(getattr(value, f.name), clean, cookie_mask)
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
    converter: Any = None  # S2.4: Converter role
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
    generation_free: frozenset[str] = frozenset()
    payload_inventory: payloads.Inventory = field(default_factory=payloads.Inventory, repr=False)
    _shutdown: AsyncExitStack = field(default_factory=AsyncExitStack, init=False)

    @classmethod
    def load(
        cls,
        paths: Paths,
        generation: str,
        tokens: TokenHolder,
        recorder: Recorder | None,
        *,
        staging: bool = False,
    ) -> Core:
        core = cls(paths, generation, tokens, recorder)
        doc = store.resolved(paths, generation)
        # S2.2: before any engine module is imported, point Playwright and Patchright
        # at this generation's browsers (as root: through browser-node, as fw). A
        # problem keeps every browser engine unloaded.
        core.browser_problem = browsers.prepare_environ(doc)
        if core.browser_problem:
            LOG.warning("browser engines off: %s", core.browser_problem)
        # A rollback can pair an older generation with a different current config.
        # Corpus comparisons allow free in-process engines and the validated
        # local document server below. Keep workers and remote services out.
        core.generation_free = frozenset(
            eid
            for eid, e in doc["engines"].items()
            if e.get("cost") == "free" and e.get("run_mode") == "inproc"
        )
        cfg = config.load(paths)
        costs = {s.id: config.effective_cost(cfg.merged, s.id) or "paid" for s in cfg.specs()}
        if "docling" in costs:
            core.health["docling"] = {
                "ok": False,
                "detail": "primary document parser missing or unverified",
                "at": time.time(),
            }
        mains: dict[str, Any] = {}
        converters: dict[str, Any] = {}
        for eid, e in sorted(doc["engines"].items()):
            if eid == cargo.NAME or e.get("kind") == "cargo":
                continue
            if eid == "docling" and (
                costs.get(eid) != "free"
                or not cfg.spec(eid).enabled
                or cfg.spec(eid).kind != "pypi"
                or cfg.spec(eid).group != "core"
                or cfg.spec(eid).table.get("entry") != e.get("entry")
                or eid not in core.generation_free
                or e.get("kind") != "pypi"
                or e.get("group") != "core"
                or e.get("entry") != "frankenweb.engines.docling:Docling"
                or e.get("resolved") != "docling-slim" + cfg.spec(eid).table["version"]
            ):
                continue
            if staging and (costs.get(eid) != "free" or eid not in core.generation_free):
                continue
            if e.get("run_mode") in ("worker", "remote"):
                expected = "free" if e["run_mode"] == "worker" else "free-remote"
                if e.get("cost") != expected or costs.get(eid) != expected:
                    continue
            if e.get("run_mode") == "remote":
                if e.get("entry") != "frankenweb.engines.searxng:Remote":
                    continue
            elif e.get("run_mode") not in {"inproc", "worker"} or not e.get("entry"):
                continue
            if e["run_mode"] == "worker" and e["entry"] != "frankenweb.engines.searxncrawl:Engine":
                raise ValueError(f"{eid}: unknown worker adapter")
            mod_name, _, cls_name = e["entry"].partition(":")
            engine_cls = getattr(importlib.import_module(mod_name), cls_name)
            version = "remote" if e["run_mode"] == "remote" else e["resolved"].split("==")[-1]
            if e["run_mode"] == "worker":
                from .workers.client import spec_for
                from .workers.engine import WorkerEngine

                if not issubclass(engine_cls, WorkerEngine) or not engine_cls.MODULE:
                    raise ValueError(f"{eid}: expected a worker adapter")
                spec = cfg.spec(eid)
                worker = spec_for(
                    paths.store, paths.run, doc, eid, engine_cls.MODULE, spec.get("env_allow", ())
                )
                e = dict(e, worker=worker.as_dict())
            engine = engine_cls(EngineContext(eid, version, e))
            roles = roles_of(engine)
            if "browser" in roles and core.browser_problem:
                core.health[eid] = {"ok": False, "detail": core.browser_problem, "at": time.time()}
                continue
            if "main_content" in roles:
                mains[eid] = engine
            if "converter" in roles:
                converters[eid] = engine
            core.slots[eid] = chains_mod.Slot(engine, costs.get(eid, "paid"))
            if "fetcher" in roles:
                core.fetchers.append(engine)
        # The document service is optional and must be free in both sources.
        eid = cargo.NAME
        entry = doc["engines"].get(eid)
        if (
            entry
            and costs.get(eid) == "free"
            and cfg.spec(eid).enabled
            and cfg.spec(eid).kind == "cargo"
        ):
            server = documents.load(paths.gen_dir / generation, entry)
            if server is None:
                core.health[eid] = {
                    "ok": False,
                    "detail": "local build missing or refused",
                    "at": time.time(),
                }
            else:
                core.generation_free |= {eid}
                core.slots[eid] = chains_mod.Slot(server, "free")
                core.fetchers.append(server)
        # Chains name [engines] ids only: a [browsers] entry is a binary, not a step.
        core.chains = chains_mod.load(
            paths,
            engine_ids={s.id for s in cfg.specs() if s.section == "engines"},
            browser_ids={s.id for s in cfg.specs() if s.section == "browsers"},
        )
        core.thresholds = judge.Thresholds.from_env()
        wanted = core.chains.main_content
        # Neither conversion role has a guarded invocation.
        paid = core.paid_ids()
        if wanted in mains and wanted in paid:
            raise chains_mod.ChainError(f"convert.main_content: {wanted} is paid or metered")
        core.main_content = mains.get(wanted) or next(
            (engine for eid, engine in mains.items() if eid not in paid), None
        )
        wanted = core.chains.converter
        if wanted and wanted not in converters:
            raise chains_mod.ChainError(f"[convert] converter {wanted}: not loaded as a converter")
        if wanted in paid:
            raise chains_mod.ChainError(f"convert.converter: {wanted} is paid or metered")
        core.converter = converters.get(wanted) or next(
            (engine for eid, engine in converters.items() if eid not in paid), None
        )
        if core.main_content is not None and core.converter is None:
            LOG.warning("no converter loaded: pages are served as selected HTML")
        if not staging:
            core.guard = guard_mod.make_guard(core.chains.guard, paths.data / "spend.sqlite")
        try:
            core.cache = cache_mod.Cache(paths.cache, core.chains)
            core._shutdown.callback(core.cache.close)
        except Exception as exc:  # noqa: BLE001 - no cache is slower, not broken
            LOG.error("fetch cache unusable, running without it: %s", type(exc).__name__)
        session_setting = os.environ.get("SITE_SESSIONS", "")
        refs = refs_from(
            {n: (c.ref, c.domains) for n, c in core.chains.sessions.items()},
            session_setting,
        )
        core.sessions = OpSessionStore(
            refs,
            tokens,
            watch=logs.REDACTOR,
            discover=session_setting.strip().lower() in ("", "auto"),
        )
        core.pacer = Pacer.from_chains(core.chains)
        core.routes = routes_mod.load(tokens)
        return core

    def engines(self) -> list[Any]:
        seen = {id(e.engine): e.engine for e in self.slots.values()}
        for e in [*self.fetchers, self.main_content, self.converter]:
            if e is not None:
                seen.setdefault(id(e), e)
        return list(seen.values())

    async def start(self) -> None:
        # Unwind partial starts immediately, including a cancelled engine.
        # On success transfer the cache and engine stops to the serving Core.
        async with self._shutdown as pending:
            for engine in self.engines():
                pending.push_async_callback(engine.stop)
                await engine.start()
            self._shutdown = pending.pop_all()

    async def stop(self) -> None:
        self.payload_inventory = payloads.Inventory()
        await self._shutdown.aclose()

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
            self.payload_inventory.sweep()
            await asyncio.sleep(every_s)

    def runner(
        self, resolved: Session | SessionError | None = None, mask: logs.CookieMask | None = None
    ) -> chains_mod.Runner:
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
            converter=self.converter,
            routes=self.routes,
            sessions=self.sessions,
            resolved=resolved,
            pacer=self.pacer,
            mask=mask,
        )

    async def fetch(
        self,
        url: str,
        timeout_s: float = 15.0,
        attempts: list[chains_mod.Attempt] | None = None,
        opts: chains_mod.RequestOpts | None = None,
    ) -> tuple[dict[str, Any], chains_mod.ChainResult]:
        """(envelope as a JSON dict, the chain result) for one URL. attempts, when
        given, is filled as the chain runs, so the caller keeps them on an exception.
        opts: what the caller asked of this request (chains.RequestOpts)."""
        env, res = await self.fetch_envelope(url, timeout_s, attempts, opts)
        return to_json(env), res

    async def fetch_envelope(
        self,
        url: str,
        timeout_s: float = 15.0,
        attempts: list[chains_mod.Attempt] | None = None,
        opts: chains_mod.RequestOpts | None = None,
        *,
        scopes: set[tuple[str, str]] | None = None,
        on_session: Callable[[Session], None] | None = None,
        payload_owner: str = "local",
    ) -> tuple[Envelope, chains_mod.ChainResult]:
        """(Envelope, the chain result): what the cache stores and render() reads."""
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
            automatic = self.sessions is not None and self.sessions.auto_site(wanted)
            if automatic and self.sessions and self.sessions.unlisted(wanted):
                await self.sessions.discover_now()  # the list may be readable again
            unknown = self.sessions.unlisted(wanted) if automatic and self.sessions else ""
            if unknown:
                # A saved login may exist but cannot be found: say so, and let routes
                # that must not answer logged out stop at once.
                read_error = SessionUnknown(unknown)
                notes.append(unknown)
            elif self.sessions is None or not self.sessions.configured(wanted):
                if wanted == "ebay" and not automatic:
                    notes.append(f"eBay session is missing. {LOGIN_HINT}.")
                elif not automatic and not (
                    wanted == "makerworld" and site and site.route == "makerworld-download"
                ):
                    notes.append(f"session {wanted} is not configured; fetched logged out")
            else:
                try:
                    session = await self.sessions.get(wanted)
                except SessionError as exc:
                    read_error = exc
                    notes.append("session locked" if exc.locked else str(exc))
                if session is not None:
                    if warning := self.sessions.expired_warning(wanted):
                        notes.append(warning)
                    cookies = self.sessions.cookies_for(session, url)
        applied = session.cache_scope if session and cookies else ""
        if on_session and applied and session and opts.fresh and opts.cursor is None:
            on_session(session)
        if applied and scopes is not None:
            scopes.add((wanted, applied))
        # Prefer a signed-in sheet. Only reuse a generic fallback within the
        # same eligible scope and when the route did not veto caching.
        variants = ("session", "") if site and site.route and applied else ("",)
        keys = {
            v: cache_mod.make_key(
                url,
                applied,
                opts.ocr,
                opts.wait,
                v,
                keep_duplicates=opts.keep_duplicates,
                intent=opts.intent,
            )
            for v in variants
        }

        def eligible() -> bool:
            return not applied or bool(session and self.sessions and self.sessions.current(session))

        # Public intent results have their own keys. Scoped intent evidence only
        # lives in the active request, where the session is still authorized.
        use_cache = opts.intent is None or not wanted
        # The element14 terms prohibit retaining product data, including cursor pages.
        if site and site.route == "element14":
            use_cache = False
        if opts.cursor is not None:
            # A checksum protects against typos only. Authorize the key before
            # touching SQLite and check the returned session again after I/O.
            ref = opts.cursor.entry
            key = ref.partition(".")[0]
            if not use_cache or self.cache is None or key not in keys.values() or not eligible():
                raise cache_mod.EntryGone
            variant = next(v for v, k in keys.items() if k == key)
            hit = await asyncio.to_thread(self.cache.entry, ref, opts.cursor.cached_at)
            result = await asyncio.to_thread(self._from_cache, hit, notes, started, variant, url)
            if not eligible():
                raise cache_mod.EntryGone
            if not wanted:
                result[0].available_on_request = self.payload_inventory.cached(
                    payload_owner, hit.ref
                )
            return result
        if self.cache is not None and use_cache and not opts.fresh and eligible():
            for variant, key in keys.items():
                hit = await asyncio.to_thread(self.cache.get, key)
                if hit is None:
                    continue
                try:
                    result = await asyncio.to_thread(
                        self._from_cache, hit, notes, started, variant, url
                    )
                except cache_mod.EntryGone:
                    continue
                if eligible():
                    if not wanted:
                        result[0].available_on_request = self.payload_inventory.cached(
                            payload_owner, hit.ref
                        )
                        if (
                            result[0].available_on_request is None
                            and result[1].step == "route:printables"
                            and any(
                                isinstance(block, Table) and block.caption == "Files"
                                for block in result[0].blocks
                            )
                        ):
                            # Cached page text has no live source for file capabilities.
                            break
                    return result
        with logs.REDACTOR.protect(cookies or []) as clean:
            # Canonicalizing a product URL must never grant a route a session
            # that was out of scope for the requested URL and its redactor.
            resolved = session or read_error
            if wanted and resolved is None:
                resolved = SessionError("session unavailable for this request")
            elif session and session.state == "logged_in" and not cookies:
                resolved = SessionError("session outside the requested site")
            res = await self.runner(resolved, clean if cookies else None).run(
                url, timeout_s, attempts, opts, cookies
            )
            if self.sessions and session and applied and res.cache_variant == "session":
                self.sessions.accept(session)
            # Sanitize engine-controlled fields before both serialization paths.
            base = res.final_url or url
            private = res.discovered.private_targets
            res.discovered = replace(res.discovered, private_targets=frozenset())

            def public(text: str) -> str:
                return payloads.strip_private_links(clean(utf8(text)), base, private)

            url = payloads.public_location(clean(url))
            res.final_url = payloads.public_location(clean(res.final_url))
            if (
                res.status in {"ok", "partial"}
                and res.extraction
                and (identity := res.extraction.fields.get("identity"))
                and isinstance(identity.resolved, str)
            ):
                res.title = identity.resolved
            res.title = public(res.title)
            res.blocks = _clean_block(res.blocks, public, clean if cookies else None)
            res.content_type = clean(res.content_type)
            res.markdown = public(res.markdown)
            res.warnings = [public(w) for w in res.warnings]
            attachment = res.attachment
            if attachment:
                res.attachment = replace(
                    attachment, item=replace(attachment.item, name=clean(attachment.item.name))
                )
            for attempt in res.attempts:
                attempt.reason = public(attempt.reason)
            evidence = (
                _clean_block(extraction.publish(res.extraction), public, clean if cookies else None)
                if res.extraction and (not wanted or opts.intent is not None)
                else None
            )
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
        env.extraction = evidence
        if res.engine_id:
            env.engine = EngineRef(res.engine_id, res.engine_version, self.generation, res.step)
        env.chars_total = env.chars = len(env.markdown)
        if self.cache is not None and res.no_cache:
            for key in keys.values():
                await asyncio.to_thread(self.cache.discard, key)
        elif self.cache is not None and use_cache and eligible() and res.cache_variant in keys:
            # The whole envelope, before any cut or rendering, without this request's notes.
            cache = self.cache

            def store_page() -> cache_mod.Hit | None:
                doc = to_json(env)
                # Traversal exclusions belong to the cached page. Capability IDs belong to callers.
                if not eligible():
                    return None
                return cache.put(
                    keys[res.cache_variant], doc, attachment_targets=res.discovered.targets
                )

            stored = await asyncio.to_thread(store_page)
            if stored is not None:
                res.cache_ref = stored.ref
                env.cached_at, env.expires_at = stored.cached_at, stored.expires_at
        if wanted and self.sessions and (warning := self.sessions.expired_warning(wanted)):
            if warning not in notes:
                notes.append(warning)
        if not _ebay_api_answer(res.step, res.cache_variant, env.status):
            env.warnings.extend(notes)
        if res.attachment and session and applied and eligible() and self.sessions:
            store, session_ref = self.sessions, weakref(session)

            def authorized() -> bool:
                current = session_ref()
                return current is not None and store.current(current)

            env.available_on_request = self.payload_inventory.add(
                payloads.Discovery((res.attachment,)),
                payload_owner,
                None,
                payloads.MAX_AGE,
                env.fetched_at,
                authorized=authorized,
            )
            if env.available_on_request is None:
                env.warnings.append("File exceeds the available download capacity")
        if (
            not wanted
            and env.status in {"ok", "partial"}
            and (res.discovered.candidates or res.discovered.omitted or res.discovered.scan_limited)
        ):
            if env.expires_at:
                ttl = dt.datetime.fromisoformat(env.expires_at).timestamp() - time.time()
            else:
                ttl = cache_mod.ttl_for(
                    domain_of(env.final_url),
                    env.content_type,
                    plan.cache_rules,
                    plan.cache_default_ttl_s,
                )
            env.available_on_request = self.payload_inventory.add(
                res.discovered, payload_owner, res.cache_ref, ttl, env.fetched_at
            )
        return env, res

    async def read_payload(
        self,
        result: str,
        item: str,
        *,
        owner: str = "local",
        attempts: list[chains_mod.Attempt] | None = None,
        approver: chains_mod.Approver | None = None,
        download_origin: str = "",
    ) -> Envelope:
        """Select a single capability. The caller never supplies a fetch URL."""
        attempts = [] if attempts is None else attempts
        started = time.monotonic()
        envelope = Envelope("frankenweb://payload", "frankenweb://payload", title="Payload")

        def blocked(reason: str) -> Envelope:
            envelope.status = "blocked"
            envelope.warnings.append(reason)
            cost, credits = chains_mod.total_cost(attempts)
            envelope.cost = Cost(cost, time.monotonic() - started, credits)
            return envelope

        selected = self.payload_inventory.select(owner, result, item)
        if selected is None:
            return blocked("Payload expired, unknown, or outside this caller scope")
        parent, candidate = selected
        envelope.title = candidate.item.name
        envelope.fetched_at = parent.captured_at
        envelope.content_type = candidate.item.content_type
        envelope.payload = PayloadProvenance(
            result, item, candidate.url, parent.captured_at, "metadata"
        )
        body = candidate.body

        def current() -> bool:
            return self.payload_inventory.select(owner, result, item) is not None

        if candidate.binary:
            authorized = None
            if not download_origin:
                return blocked("A public HTTP origin is required for a download link")
            if (
                candidate.item.size is not None
                and candidate.item.size > payloads.MAX_DOWNLOAD_BYTES
            ):
                return blocked("File exceeds the 100 MB download limit")
            if candidate.load is not None:
                try:
                    loaded = await candidate.load()
                    body, authorized = loaded.body, loaded.authorized
                except payloads.DownloadBlocked as exc:
                    return blocked(str(exc))
                except routes_mod.base.ResponseTooLarge:
                    return blocked("File exceeds the 100 MB download limit")
                except routes_mod.base.budget.LimitExceeded:
                    return blocked("The file metadata exceeded the response limit")
                except TimeoutError:
                    return blocked("File download timed out")
            if not body:
                return blocked("The file is unavailable")
            if not current() or (authorized is not None and not authorized()):
                return blocked("Payload expired")
            envelope.download = self.payload_inventory.offer(
                candidate.item, body, parent, download_origin, authorized=authorized
            )
            if envelope.download is None:
                return blocked("File exceeds the available download capacity")
            envelope.payload = replace(envelope.payload, parser="download")
            envelope.status = "ok"
            envelope.cost = Cost(wall_s=time.monotonic() - started)
            return envelope

        runner = self.runner()
        if candidate.item.availability == "linked":
            reply, engine, reason = await runner.read_linked_payload(
                candidate.url, attempts, chains_mod.RequestOpts(approver=approver), current
            )
            if reply is None:
                return blocked(reason)
            if not current():
                return blocked("Payload expired")
            body = reply.raw or b""
            envelope.content_type = payloads.media_type(reply.content_type)
            envelope.engine = EngineRef(
                engine, runner.engines[engine].engine.version, self.generation, "http"
            )
        elif candidate.item.availability == "metadata_only":
            return blocked("Only metadata was retained for this payload")
        if envelope.content_type == "application/pdf":
            markdown, parser = await runner.parse_payload_pdf(candidate.url, body, attempts)
            blocks = []
        else:
            markdown, parser, blocks = await asyncio.to_thread(
                payloads.preview, body, envelope.content_type
            )
        if not current():
            return blocked("Payload expired")
        envelope.payload = replace(envelope.payload, parser=parser)
        envelope.markdown = markdown
        envelope.blocks = [*blocks]
        envelope.status = "ok" if parser != "opaque" else "partial"
        if parser == "opaque":
            envelope.warnings.append("Payload content is opaque. Only metadata is available.")
            if candidate.item.size is not None:
                envelope.blocks.append(
                    Table(
                        columns=["Name", "Size (bytes)", "Type"],
                        rows=[
                            [candidate.item.name, str(candidate.item.size), envelope.content_type]
                        ],
                    )
                )
        cost, credits = chains_mod.total_cost(attempts)
        envelope.cost = Cost(cost, time.monotonic() - started, credits)
        return envelope

    def _from_cache(
        self, hit: cache_mod.Hit, notes: list[str], started: float, variant: str, requested_url: str
    ) -> tuple[Envelope, chains_mod.ChainResult]:
        try:
            env = restore_cursor(hit.envelope)
        except cursor_mod.CursorExpired:
            raise cache_mod.EntryGone from None
        if env.status not in cache_mod.CACHED_STATUSES:
            raise cache_mod.EntryGone
        # A persistent entry may predate a route-only rule. Apply today's rule
        # to both ends of a redirect before serving either a hit or a cursor.
        step = env.engine.step if env.engine else ""
        if self.chains:
            for url in (requested_url, env.final_url):
                try:
                    site = self.chains.site_for(url)
                except ValueError:
                    raise cache_mod.EntryGone from None
                if site and site.chain == () and (not site.route or step != f"route:{site.route}"):
                    raise cache_mod.EntryGone
        env.from_cache = True
        env.cached_at, env.expires_at = hit.cached_at, hit.expires_at
        env.cost = Cost(wall_s=round(time.monotonic() - started, 3))
        if not _ebay_api_answer(step, variant, env.status):
            env.warnings.extend(notes)
        res = chains_mod.ChainResult(
            env.status,
            step=env.engine.step if env.engine else "",
            engine_id=env.engine.id if env.engine else "",
            engine_version=env.engine.version if env.engine else "",
            final_url=env.final_url,
            content_type=env.content_type,
            title=env.title,
            markdown=env.markdown,
            blocks=env.blocks,
            from_cache=True,
            cache_variant=variant,
            cache_ref=hit.ref,
            cache_age_s=round(hit.age_s, 3),
            discovered=payloads.Discovery(targets=hit.attachment_targets),
        )
        return env, res


def make_app(
    core: Core, admin: bool, *, bearer: AccessKey | None = None, instance: bytes | None = None
):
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
        return JSONResponse(
            {"error": "cursor expired: ask again without cursor, optionally with fresh=true"},
            status_code=410,
        )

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
            render_opts = parse_options(body)  # S2.4: format, max_chars, cursor, fields, sections
            call.format = "+".join(render_opts.formats)
            peer = req.client.host if req.client else ""
            owner = "http:" + session_label(
                json.dumps(
                    [
                        peer,
                        req.headers.get("mcp-session-id", ""),
                        req.headers.get("x-fw-payload-scope", ""),
                        call.client,
                    ]
                )
            )
            if req.url.path == "/v0/read_payload":
                result, item = payload_selection(body)
                call.tool = "read_payload"
                attempts: list[chains_mod.Attempt] = []
                env = await core.read_payload(
                    result,
                    item,
                    owner=owner,
                    attempts=attempts,
                    download_origin=payloads.download_origin(
                        str(req.url), req.headers.get("x-forwarded-proto", "")
                    )
                    if not admin
                    else "",
                )
                call.engines_tried = [a.stats() for a in attempts]
                call.status, call.wall_s = env.status, env.cost.wall_s
                call.cost_class, call.credits = env.cost.cost_class, env.cost.credits
                if env.engine:
                    call.winner, call.winner_version = env.engine.id, env.engine.version
                output = render(env, render_opts)
                call.chars = sum(len(t) for t in output.texts)
                call.tokens_est = output.tokens_est
                return JSONResponse({"blocks": output.texts, "formats": list(output.formats)})
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                raise InputError("url must be an http(s) URL")
            timeout = body.get("timeout", 15)
            lo, hi = TIMEOUT_RANGE_S
            if (
                not isinstance(timeout, int | float)
                or isinstance(timeout, bool)
                or not lo <= timeout <= hi
            ):
                raise InputError(f"timeout must be a number of seconds from {lo:g} to {hi:g}")
            opts = request_opts(body)
        except InputError as exc:
            call.status = "bad_request"
            return JSONResponse({"error": str(exc)}, status_code=422)
        attempts: list[chains_mod.Attempt] = []
        try:
            return await _fetch_and_render(
                url, float(timeout), render_opts, call, attempts, opts, owner
            )
        except cache_mod.EntryGone, cursor_mod.CursorExpired:
            return expired(call)
        except (InputError, cursor_mod.BadCursor) as exc:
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
        render_opts: RenderOpts,
        call: Call,
        attempts: list[chains_mod.Attempt],
        opts: chains_mod.RequestOpts,
        owner: str,
    ) -> JSONResponse:
        env, res = await core.fetch_envelope(url, timeout, attempts, opts, payload_owner=owner)
        # Structured attempts, never parsed from the labels: no reason text reaches the DB.
        call.engines_tried = [a.stats() for a in res.attempts]
        call.cost_class, call.credits = res.cost_class, res.credits
        call.cache_hit, call.cache_age_s = res.from_cache, res.cache_age_s
        if env.engine:
            call.winner, call.winner_version = env.engine.id, env.engine.version
        call.status = env.status
        out = await asyncio.to_thread(render, env, render_opts, entry=res.cache_ref)
        call.chars = sum(len(b) for b in out.texts)
        call.tokens_est = out.tokens_est
        call.wall_s = env.cost.wall_s
        return JSONResponse({"blocks": out.texts, "formats": list(out.formats)})

    routes = [
        Route("/health", health),
        Route("/v0/fetch", fetch, methods=["POST"]),
        Route("/v0/read_payload", fetch, methods=["POST"]),
    ]

    if admin:
        from .corpus.probe import case_route

        routes.append(case_route(core, instance=instance))

        async def status(_req: Request) -> JSONResponse:
            return JSONResponse(
                {
                    "generation": core.generation,
                    "fetchers": [e.id for e in core.fetchers],
                    "engines": {eid: roles_of(s.engine) for eid, s in core.slots.items()},
                    "main_content": core.main_content.id if core.main_content else None,
                    "health": core.health,
                    "sessions": "unlocked" if core.tokens.loaded else "locked",
                    "connect": core.tokens.connect,
                }
            )

        async def secrets(_req: Request) -> JSONResponse:
            try:
                who = await asyncio.to_thread(core.tokens.whoami)
                return JSONResponse({"sessions": "unlocked", "connect_check": who})
            except SessionLocked as exc:
                return JSONResponse({"sessions": "locked", "error": str(exc)})
            except OpError as exc:
                # Only our own Connect messages (status code, time limit); anything
                # else could carry a diagnostic and stays out.
                detail = str(exc)
                if not detail.startswith(("Connect ", "1Password Connect is off")):
                    detail = "Connect check failed"
                return JSONResponse({"sessions": "unlocked", "error": detail})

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
                out.extend(item for item in core.sessions.status() if "ref" not in item)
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
    from .mcp.server import application

    return application(core, routes, bearer)


def payload_selection(body: dict[str, Any]) -> tuple[str, str]:
    result, item = body.get("result"), body.get("id")
    if body.keys() - {"result", "id", "format", "max_chars", "max_response_bytes"}:
        raise InputError("Payload selection accepts one result and item ID plus format and limits")
    if not isinstance(result, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{24}", result):
        raise InputError("Expected an opaque payload result ID")
    if not isinstance(item, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16}", item):
        raise InputError("Expected an opaque payload item ID")
    return result, item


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
        try:
            cursor = cursor_mod.decode(raw)
        except cursor_mod.BadCursor as exc:
            raise InputError(str(exc)) from None
    try:
        intent = extraction.parse_intent(body["intent"]) if "intent" in body else None
    except ValueError as exc:
        raise InputError(str(exc)) from None
    return chains_mod.RequestOpts(
        session=session, fresh=fresh, ocr=ocr, wait=wait, cursor=cursor, intent=intent
    )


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

    class Listener(uvicorn.Server):
        # Uvicorn normally reinstalls and re-raises SIGTERM after serving.
        # Both listeners must finish before the one shared Core shuts down.
        @contextmanager
        def capture_signals(self) -> Generator[None]:
            yield

    instance = proof.receive()
    bearer = AccessKey.receive()

    tokens = TokenHolder()
    fd = os.environ.get("FW_TOKEN_FD")
    if fd:
        os.set_inheritable(int(fd), False)  # no child of the core may read later frames
        tokens.follow(int(fd))
    retention = int(os.environ.get("FW_STATS_RETENTION_DAYS", "180"))
    recorder = Recorder(paths.stats_db, retention)
    async with AsyncExitStack() as cleanup:
        cleanup.callback(recorder.close)
        core = Core.load(paths, generation, tokens, recorder)
        cleanup.push_async_callback(core.stop)
        await core.start()
        paths.run.mkdir(parents=True, exist_ok=True)
        paths.core_sock.unlink(missing_ok=True)
        public = Listener(
            uvicorn.Config(
                make_app(core, admin=False, bearer=bearer),
                proxy_headers=False,
                host=host,
                port=port,
                log_level="warning",
                access_log=False,
                log_config=None,  # uvicorn's records go through logs.setup()'s handler
            )
        )
        admin = Listener(
            uvicorn.Config(
                make_app(core, admin=True, instance=instance),
                uds=str(paths.core_sock),
                log_level="warning",
                access_log=False,
                log_config=None,
            )
        )

        def shutdown() -> None:
            public.should_exit = admin.should_exit = True

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, shutdown)
            cleanup.callback(loop.remove_signal_handler, sig)
        LOG.info("core of generation %s on %s:%s", generation, host, port)
        health_task = asyncio.create_task(core.health_loop())
        sweep_task = asyncio.create_task(core.sweep_loop())
        discovery_task = (
            asyncio.create_task(core.sessions.discover_at_startup()) if core.sessions else None
        )
        try:
            await asyncio.gather(public.serve(), admin.serve())
        finally:
            tasks = [health_task, sweep_task]
            if discovery_task is not None:
                tasks.append(discovery_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="frankenweb.core")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9555)
    ap.add_argument("--generation", required=True)
    ap.add_argument("--require-mcp-handoff", action="store_true")
    args = ap.parse_args(argv)
    if args.require_mcp_handoff and not os.environ.get(FD):
        ap.error("Missing live launcher channel")
    hardening.no_dumps()  # the token lives in this process
    logs.setup(logging.INFO)  # JSON lines on stderr, scrubbed of session values
    asyncio.run(serve(resolve(), args.host, args.port, args.generation))
    return 0


if __name__ == "__main__":
    sys.exit(main())
