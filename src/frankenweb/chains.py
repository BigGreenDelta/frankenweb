"""Fetch chains: chains.toml plus chains.local.toml, and the runner that walks them.

Config. The repo file holds the defaults; chains.local.toml changes them in memory
only. Merge rules:

- [steps]: a step in the local file replaces the whole step (string, list or table).
- [convert], [cache], [pacing] and [guard]: key by key. Local [[cache.rule]] and
  [[pacing.rule]] entries go before the repo's.
- [chain.<name>] and [session.<name>]: key by key per name; a new name adds one.
- [[site]]: local entries go before the repo's; the first match wins, so a local
  entry for the same pattern overrides the repo one.
- schema in the local file is ignored. Any other top-level key is an error.

Everything is strict: unknown keys, wrong value types, unknown step names and
unknown engine ids are errors, as in engines.toml.

Environment knobs keep the meaning they had in the old router:

- FETCH_TIERS: the steps to run and their order (old names local = docs,
  firecrawl = paid are accepted).
- FETCH_MIN_CHARS: min_chars of the default chain.
- FETCH_VPN_PROXY: the proxy of the vpn step (via proxy = "env:FETCH_VPN_PROXY").
- FETCH_SHELL_RATIO, FETCH_MIN_COVERAGE: judge thresholds (judge.Thresholds).

Runner. Steps run cheapest first. After each, the judge decides: accept, keep as a
fallback and go on, or stop (404/410, binary). The escalation rules are the old
router's (his fork, crawler/fetch_chain.py):

- a short but real page does not earn a stealth browser or paid credits;
- the vpn step runs only after a step was blocked;
- the paid step runs last whatever order a chain, site rule or FETCH_TIERS gives,
  only when no free step returned the page, never after a free browser loaded it,
  and only when the guard allows it (any engine of cost paid or metered, and any
  engine on the paid step);
- a document (PDF, Office) switches to the documents chain (B1);
- a 404 or 410 stops the chain at once.

An engine whose last health check failed is tried after the healthy ones of its
step, not skipped: one failed probe must not disable it for good.

Site routes (S2.2, frankenweb.routes): a [[site]] rule with a route runs that route
before the chain. Its page is the answer when it works; otherwise the chain runs as
usual (a route only adds content), skipping the steps the route already ran in
effect. A route may also stop the chain (an AliExpress slider). A route that
enriches (Amazon) adds its blocks to the page another step returned. Routes get
free engines only.
"""

import asyncio
import copy
import fnmatch
import ipaddress
import json
import logging
import math
import os
import posixpath
import re
import socket
import time
import tomllib
import traceback
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial as bind
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import parse_qsl, unquote, urlsplit

from . import extraction as extraction_mod
from . import judge, logs, payloads
from .engines.base import (
    BrowserOpts,
    BrowserProvider,
    Captured,
    Converter,
    Cookies,
    DocParser,
    EngineReply,
    Fetcher,
    FetchOpts,
    MainContent,
    PageWait,
    ParseOpts,
    request_cookies,
)
from .envelope import blocks as blocks_mod
from .envelope import budget, normalise
from .envelope import convert as convert_mod
from .envelope.convert import page_title as page_title  # re-exported (S2.1 interface)
from .envelope.types import Block, CostClass, Cursor, ProductFacts, Status
from .hosts import canonical_host
from .paths import Paths
from .sessions import Session
from .sessions.sites import SITES, live_cookies

if TYPE_CHECKING:
    from .routes.base import Route, RouteContext, RouteResult
    from .sessions import SessionError, SessionStore

SCHEMA = 1
STEP_NAMES = ("http", "browser", "stealth", "vpn", "docs", "paid")
SHAPES: dict[str, judge.StepShape] = {
    "http": "http",
    "vpn": "http",
    "browser": "rendered",
    "stealth": "rendered",
    "docs": "document",
    "paid": "final",
}
RENDERED_STEPS = ("browser", "stealth")
OLD_TIER_NAMES = {"local": "docs", "firecrawl": "paid"}
WHEN = {"blocked_seen"}
PAID_COSTS = {"paid", "metered"}
# Engines whose requests leave from someone else's servers: never paced, never given
# a session's cookies.
REMOTE_COSTS = {"paid", "metered", "free-remote"}
# Warnings that end a request on an identified document: nothing is fetched after.
DOCUMENT_STOPS = frozenset({"document deadline", "document timeout"})

TOP_KEYS = {"schema", "steps", "convert", "chain", "site", "cache", "session", "guard", "pacing"}
STEP_KEYS = {"engines", "proxy", "when"}
CONVERT_KEYS = {"main_content", "converter"}
CHAIN_KEYS = {"steps", "min_chars"}
SITE_KEYS = {"match", "chain", "route", "browser", "session", "files_container", "query"}
# A session name: what a caller can give as RequestOpts.session (/v0/fetch checks it).
SESSION_NAME_RE = re.compile(r"[a-z0-9_-]{1,40}")
CACHE_KEYS = {"default_ttl_s", "max_bytes", "rule"}
CACHE_RULE_KEYS = {"match", "content_types", "ttl_s"}
DEFAULT_CACHE_MAX_BYTES = 512 * 1024 * 1024
SESSION_KEYS = {"ref", "domains"}
GUARD_KEYS = {"day_credits", "call_credits", "ask"}
PACING_KEYS = {"gap_s", "rule"}
PACING_RULE_KEYS = {"match", "gap_s"}


class ChainError(ValueError):
    pass


# ---------------------------------------------------------------- config


@dataclass(frozen=True)
class Step:
    name: str
    engines: tuple[str, ...]
    proxy: str | None = None  # a URL, or "env:NAME" read when the step runs
    when: str | None = None  # "blocked_seen": only after a step was blocked


@dataclass(frozen=True)
class Chain:
    name: str
    steps: tuple[str, ...]
    min_chars: int


@dataclass(frozen=True)
class Site:
    match: str  # glob over host + path, e.g. "www.amazon.co.uk/dp/*"
    chain: tuple[str, ...] | None = None
    route: str = ""  # S2.2
    browser: str = ""  # engine id that plays the browser step on this site
    session: str = ""  # S2.3: site_sessions name
    files_container: str = ""  # ID of the primary file list, when generic markup is ambiguous
    query: str = ""  # required key=value pair, if the path also serves other operations

    def matches(self, url: str) -> bool:
        parts = urlsplit(url)
        host = canonical_host(parts.hostname or "")
        path = parts.path or "/"
        pattern, slash, tail = self.match.partition("/")
        if not slash:
            return fnmatch.fnmatchcase(host + path, self.match)
        # A wildcard in the host must never consume any of the path.
        if not fnmatch.fnmatchcase(host, pattern):
            return False
        if self.chain == ():
            # Check route-only rules before the browser can normalise aliases
            # into a page the generic chain must never return.
            path = posixpath.normpath(unquote(path).replace("\\", "/")).lower()
            path = "/" + path.lstrip("/")
            tail = tail.lower()
        if not fnmatch.fnmatchcase(path, "/" + tail):
            return False
        if not self.query:
            return True
        key, _, value = self.query.partition("=")
        return [v for k, v in parse_qsl(parts.query, keep_blank_values=True) if k == key] == [value]


@dataclass(frozen=True)
class CacheRule:
    ttl_s: int
    match: tuple[str, ...] = ()  # host globs
    content_types: tuple[str, ...] = ()  # content-type globs


@dataclass(frozen=True)
class GuardBudget:
    """[guard]: the spending guard's budget (guard.BudgetGuard)."""

    day_credits: float
    call_credits: float
    ask: bool = True


@dataclass(frozen=True)
class PaceRule:
    gap_s: tuple[float, float]  # the random gap between two fetches, low and high
    match: tuple[str, ...] = ()  # host globs; one queue for all hosts of a rule


@dataclass(frozen=True)
class SessionConf:
    ref: str  # an op:// reference: where the storage_state lives, not a secret
    domains: tuple[str, ...] = ()  # needed when the name is not a built-in site


@dataclass(frozen=True)
class Chains:
    steps: dict[str, Step]
    chains: dict[str, Chain]
    sites: tuple[Site, ...] = ()
    main_content: str = ""
    converter: str = ""
    cache_default_ttl_s: int = 86400
    cache_rules: tuple[CacheRule, ...] = ()
    cache_max_bytes: int = DEFAULT_CACHE_MAX_BYTES
    sessions: dict[str, SessionConf] = field(default_factory=dict)
    guard: GuardBudget | None = None  # None: no budget, nothing paid runs
    pacing_gap_s: tuple[float, float] = (0.0, 0.0)
    pacing_rules: tuple[PaceRule, ...] = ()
    has_local: bool = False
    order: tuple[str, ...] | None = None  # FETCH_TIERS

    def engine_ids(self) -> set[str]:
        ids = {e for s in self.steps.values() for e in s.engines}
        ids |= {s.browser for s in self.sites if s.browser}
        ids |= {self.main_content} if self.main_content else set()
        return ids | ({self.converter} if self.converter else set())

    def site_for(self, url: str) -> Site | None:
        return next((s for s in self.sites if s.matches(url)), None)

    def plan(self, url: str, document: bool = False) -> tuple[Chain, Site | None]:
        """The chain a URL starts on, and its site rule if one matches."""
        site = self.site_for(url)
        if document:
            base = self.chains["documents"]
        elif site and site.chain is not None:  # chain = [] runs no step: route only
            base = replace(self.chains["default"], name=f"site:{site.match}", steps=site.chain)
        else:
            base = self.chains["default"]
        if self.order is not None:
            base = replace(base, steps=tuple(s for s in self.order if s in base.steps))
        return base, site


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ChainError(f"{path.name}: {exc}") from None


def merge(base: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
    """Apply chains.local.toml to the repo defaults (rules in the module docstring)."""
    out = copy.deepcopy(base)
    for top, value in local.items():
        if top == "schema":
            continue
        if top not in TOP_KEYS:
            raise ChainError(
                f"unknown top-level key {top!r} in chains.local.toml "
                f"(allowed: {', '.join(sorted(TOP_KEYS))})"
            )
        if top == "site":
            if not isinstance(value, list):
                raise ChainError("site must be an array of tables ([[site]])")
            out["site"] = [*copy.deepcopy(value), *out.get("site", [])]
            continue
        if not isinstance(value, dict):
            raise ChainError(f"[{top}] must be a table")
        target = out.setdefault(top, {})
        if not isinstance(target, dict):
            raise ChainError(f"[{top}] must be a table")
        if top in ("chain", "session"):
            for name, table in value.items():
                if not isinstance(table, dict):
                    raise ChainError(f"[{top}.{name}] must be a table")
                target.setdefault(name, {}).update(copy.deepcopy(table))
        elif top in ("cache", "pacing"):
            rules = value.get("rule")
            target.update({k: copy.deepcopy(v) for k, v in value.items() if k != "rule"})
            if rules is not None:
                if not isinstance(rules, list):
                    raise ChainError(f"{top}.rule must be an array of tables ([[{top}.rule]])")
                target["rule"] = [*copy.deepcopy(rules), *target.get("rule", [])]
        else:  # steps, convert, guard: a key replaces the key
            target.update(copy.deepcopy(value))
    return out


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ChainError(f"{where} must be a list of non-empty strings")
    return tuple(value)


def _int(value: Any, where: str, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ChainError(f"{where} must be an integer of at least {minimum}")
    return value


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not value >= 0:
        raise ChainError(f"{where} must be a number of at least 0")
    if value == float("inf"):
        raise ChainError(f"{where} must be finite")
    return float(value)


def _gap(value: Any, where: str) -> tuple[float, float]:
    if not isinstance(value, list) or len(value) != 2:
        raise ChainError(f"{where} must be [low, high] in seconds")
    low, high = _number(value[0], where), _number(value[1], where)
    if high < low:
        raise ChainError(f"{where}: high must not be below low")
    return low, high


def _session_name(value: Any, where: str) -> str:
    name = _str(value, where)
    if name and not SESSION_NAME_RE.fullmatch(name):
        raise ChainError(f"{where}: a session name is 1 to 40 of a-z 0-9 _ -, got {name!r}")
    return name


def _table(doc: dict[str, Any], key: str) -> dict[str, Any]:
    value = doc.get(key, {})
    if not isinstance(value, dict):
        raise ChainError(f"[{key}] must be a table")
    return value


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ChainError(f"{where} must be a string")
    return value


def _unknown(table: dict[str, Any], allowed: set[str], where: str) -> None:
    extra = sorted(set(table) - allowed)
    if extra:
        raise ChainError(
            f"{where}: unknown key {extra[0]!r} (allowed: {', '.join(sorted(allowed))})"
        )


def _step(name: str, value: Any) -> Step:
    where = f"steps.{name}"
    if isinstance(value, str):
        if not value:
            raise ChainError(f"{where}: an engine id must not be empty; use [] for no engine")
        return Step(name, (value,))
    if isinstance(value, list):
        return Step(name, _str_list(value, where))
    if not isinstance(value, dict):
        raise ChainError(f"{where} must be an engine id, a list of engine ids or a table")
    _unknown(value, STEP_KEYS, where)
    if "engines" not in value:
        raise ChainError(f"{where}: engines is required")
    proxy = value.get("proxy")
    if proxy is not None and not (
        isinstance(proxy, str)
        and re.fullmatch(r"env:[A-Z][A-Z0-9_]*|(?:https?|socks5h?)://\S+", proxy)
    ):
        raise ChainError(f"{where}: proxy must be env:NAME or an http(s) or socks5 URL")
    when = value.get("when")
    if when is not None and when not in WHEN:
        raise ChainError(f"{where}: when must be one of {sorted(WHEN)}")
    return Step(name, _str_list(value["engines"], f"{where}.engines"), proxy, when)


def _steps_ref(value: Any, where: str) -> tuple[str, ...]:
    steps = _str_list(value, where)
    for s in steps:
        if s not in STEP_NAMES:
            raise ChainError(f"{where}: unknown step {s!r} (steps: {', '.join(STEP_NAMES)})")
    if len(set(steps)) != len(steps):
        raise ChainError(f"{where}: a step is named twice")
    return steps


def parse(
    doc: dict[str, Any],
    engine_ids: set[str] | None = None,
    has_local: bool = False,
    browser_ids: frozenset[str] | set[str] = frozenset(),
) -> Chains:
    """Validate a merged chains document. engine_ids: the [engines] ids the config
    knows. browser_ids: its [browsers] ids, named in the error when a chain uses one
    (a browser binary is not an engine a step can run)."""
    _unknown(doc, TOP_KEYS, "chains")
    if doc.get("schema") != SCHEMA:
        raise ChainError(f"schema must be {SCHEMA}")
    raw_steps = doc.get("steps")
    if not isinstance(raw_steps, dict):
        raise ChainError("[steps] is required and must be a table")
    _unknown(raw_steps, set(STEP_NAMES), "steps")
    missing = [s for s in STEP_NAMES if s not in raw_steps]
    if missing:
        raise ChainError(f"[steps] must name every step; missing: {', '.join(missing)}")
    steps = {name: _step(name, raw_steps[name]) for name in STEP_NAMES}

    convert = doc.get("convert", {})
    if not isinstance(convert, dict):
        raise ChainError("[convert] must be a table")
    _unknown(convert, CONVERT_KEYS, "convert")
    main_content = _str(convert.get("main_content", ""), "convert.main_content")
    converter = _str(convert.get("converter", ""), "convert.converter")

    raw_chains = doc.get("chain")
    if not isinstance(raw_chains, dict):
        raise ChainError("[chain.default] and [chain.documents] are required")
    chains: dict[str, Chain] = {}
    for name, table in raw_chains.items():
        where = f"chain.{name}"
        if not isinstance(table, dict):
            raise ChainError(f"[{where}] must be a table")
        _unknown(table, CHAIN_KEYS, where)
        if "steps" not in table or "min_chars" not in table:
            raise ChainError(f"[{where}] needs steps and min_chars")
        chains[name] = Chain(
            name,
            _steps_ref(table["steps"], f"{where}.steps"),
            _int(table["min_chars"], f"{where}.min_chars"),
        )
    for required in ("default", "documents"):
        if required not in chains:
            raise ChainError(f"[chain.{required}] is required")

    raw_sites = doc.get("site", [])
    if not isinstance(raw_sites, list):
        raise ChainError("site must be an array of tables ([[site]])")
    sites = []
    for i, table in enumerate(raw_sites):
        where = f"site[{i}]"
        if not isinstance(table, dict):
            raise ChainError(f"{where} must be a table")
        _unknown(table, SITE_KEYS, where)
        match = table.get("match")
        if not isinstance(match, str) or not match:
            raise ChainError(f"{where}: match is required (a glob over host and path)")
        chain = _steps_ref(table["chain"], f"{where}.chain") if "chain" in table else None
        files_container = _str(table.get("files_container", ""), f"{where}.files_container")
        if files_container and not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", files_container):
            raise ChainError(f"{where}.files_container must be a simple HTML ID")
        query = _str(table.get("query", ""), f"{where}.query")
        if query and not re.fullmatch(r"[a-zA-Z0-9_-]+=[a-zA-Z0-9_-]+", query):
            raise ChainError(f"{where}.query must be a key=value pair")
        sites.append(
            Site(
                match,
                chain,
                _str(table.get("route", ""), f"{where}.route"),
                _str(table.get("browser", ""), f"{where}.browser"),
                _session_name(table.get("session", ""), f"{where}.session"),
                files_container,
                query,
            )
        )

    cache = doc.get("cache", {})
    if not isinstance(cache, dict):
        raise ChainError("[cache] must be a table")
    _unknown(cache, CACHE_KEYS, "cache")
    rules = []
    raw_rules = cache.get("rule", [])
    if not isinstance(raw_rules, list):
        raise ChainError("cache.rule must be an array of tables ([[cache.rule]])")
    for i, table in enumerate(raw_rules):
        where = f"cache.rule[{i}]"
        if not isinstance(table, dict):
            raise ChainError(f"{where} must be a table")
        _unknown(table, CACHE_RULE_KEYS, where)
        if "ttl_s" not in table or not ({"match", "content_types"} & set(table)):
            raise ChainError(f"{where} needs ttl_s and match or content_types")
        rules.append(
            CacheRule(
                _int(table["ttl_s"], f"{where}.ttl_s"),
                _str_list(table["match"], f"{where}.match") if "match" in table else (),
                _str_list(table["content_types"], f"{where}.content_types")
                if "content_types" in table
                else (),
            )
        )

    _check_routes(sites)
    sessions: dict[str, SessionConf] = {}
    for name, table in _table(doc, "session").items():
        where = f"session.{name}"
        if not isinstance(table, dict):
            raise ChainError(f"[{where}] must be a table")
        _unknown(table, SESSION_KEYS, where)
        if not name or name != _session_name(name, f"[{where}]"):
            raise ChainError(f"[{where}]: a session name is 1 to 40 of a-z 0-9 _ -")
        ref = _str(table.get("ref", ""), f"{where}.ref")
        if not ref.startswith("op://"):
            raise ChainError(f"{where}.ref must be an op:// reference")
        domains = _str_list(table["domains"], f"{where}.domains") if "domains" in table else ()
        hosts = tuple(canonical_host(d) for d in domains)
        for raw, host in zip(domains, hosts, strict=True):
            if not host or any(c in host for c in "*?[]/@: "):
                raise ChainError(f"{where}.domains: {raw!r} is not a plain domain name")
        if not hosts and name not in SITES:
            raise ChainError(
                f"{where}.domains is required: {name} is not a built-in site "
                f"({', '.join(sorted(SITES))})"
            )
        sessions[name] = SessionConf(ref, hosts)

    raw_guard = _table(doc, "guard")
    _unknown(raw_guard, GUARD_KEYS, "guard")
    budget = None
    if raw_guard:
        if not {"day_credits", "call_credits"} <= set(raw_guard):
            raise ChainError("[guard] needs day_credits and call_credits")
        ask = raw_guard.get("ask", True)
        if not isinstance(ask, bool):
            raise ChainError("guard.ask must be true or false")
        budget = GuardBudget(
            _number(raw_guard["day_credits"], "guard.day_credits"),
            _number(raw_guard["call_credits"], "guard.call_credits"),
            ask,
        )

    pacing = _table(doc, "pacing")
    _unknown(pacing, PACING_KEYS, "pacing")
    pace_rules = []
    raw_pace = pacing.get("rule", [])
    if not isinstance(raw_pace, list):
        raise ChainError("pacing.rule must be an array of tables ([[pacing.rule]])")
    for i, table in enumerate(raw_pace):
        where = f"pacing.rule[{i}]"
        if not isinstance(table, dict):
            raise ChainError(f"{where} must be a table")
        _unknown(table, PACING_RULE_KEYS, where)
        if "match" not in table or "gap_s" not in table:
            raise ChainError(f"{where} needs match and gap_s")
        pace_rules.append(
            PaceRule(
                _gap(table["gap_s"], f"{where}.gap_s"),
                tuple(m.lower() for m in _str_list(table["match"], f"{where}.match")),
            )
        )

    out = Chains(
        steps=steps,
        chains=chains,
        sites=tuple(sites),
        main_content=main_content,
        converter=converter,
        cache_default_ttl_s=_int(cache.get("default_ttl_s", 86400), "cache.default_ttl_s"),
        cache_rules=tuple(rules),
        cache_max_bytes=_int(
            cache.get("max_bytes", DEFAULT_CACHE_MAX_BYTES), "cache.max_bytes", minimum=1
        ),
        sessions=sessions,
        guard=budget,
        pacing_gap_s=_gap(pacing["gap_s"], "pacing.gap_s") if "gap_s" in pacing else (0.0, 0.0),
        pacing_rules=tuple(pace_rules),
        has_local=has_local,
    )
    if engine_ids is not None:
        unknown = sorted(out.engine_ids() - engine_ids)
        if binaries := [i for i in unknown if i in browser_ids]:
            raise ChainError(
                f"{', '.join(binaries)}: a [browsers] entry, not an engine; "
                "chains name [engines] ids only"
            )
        if unknown:
            raise ChainError(f"unknown engine id(s) in chains: {', '.join(unknown)}")
    return out


def _check_routes(sites: list[Site]) -> None:
    """Strict: a route name must exist, and a route that needs a browser must have
    one named on its site rule."""
    from .routes import ROUTES

    for i, site in enumerate(sites):
        if not site.route:
            continue
        cls = ROUTES.get(site.route)
        if cls is None:
            known = ", ".join(sorted(ROUTES))
            raise ChainError(f"site[{i}].route: unknown route {site.route!r} (known: {known})")
        if "browser" in getattr(cls, "needs", frozenset()) and not site.browser:
            raise ChainError(
                f"site[{i}]: route {site.route} needs a browser engine (browser = ...)"
            )


def apply_env(chains: Chains, env: Mapping[str, str] | None = None) -> Chains:
    """FETCH_TIERS and FETCH_MIN_CHARS, strict: a bad value is an error."""
    env = os.environ if env is None else env
    out = chains
    tiers = env.get("FETCH_TIERS", "").strip()
    if tiers:
        names = [OLD_TIER_NAMES.get(t.strip().lower(), t.strip().lower()) for t in tiers.split(",")]
        names = [n for n in names if n]
        if not names:
            raise ChainError(f"FETCH_TIERS names no step: {tiers!r}")
        bad = [n for n in names if n not in STEP_NAMES]
        if bad:
            raise ChainError(
                f"FETCH_TIERS: unknown step {bad[0]!r} (steps: {', '.join(STEP_NAMES)})"
            )
        out = replace(out, order=tuple(dict.fromkeys(names)))
    raw = env.get("FETCH_MIN_CHARS", "").strip()
    if raw:
        if not raw.isdigit():
            raise ChainError(f"FETCH_MIN_CHARS must be a whole number, not {raw!r}")
        default = replace(out.chains["default"], min_chars=int(raw))
        out = replace(out, chains={**out.chains, "default": default})
    return out


def load(
    paths: Paths,
    engine_ids: set[str] | None = None,
    use_local: bool = True,
    env: Mapping[str, str] | None = None,
    browser_ids: frozenset[str] | set[str] = frozenset(),
) -> Chains:
    base_file = paths.defaults / "chains.toml"
    if not base_file.is_file():
        raise ChainError(f"no chains.toml in {paths.defaults}")
    doc = _load_toml(base_file)
    local_file = paths.local / "chains.local.toml"
    has_local = use_local and local_file.is_file()
    if has_local:
        doc = merge(doc, _load_toml(local_file))
    return apply_env(parse(doc, engine_ids, has_local, browser_ids), env)


# ---------------------------------------------------------------- conversion (B2)


def absolute_links(markdown: str, page_url: str, html: str = "") -> str:
    """B2: resolve every relative link and #fragment against the page URL, or the
    page's <base href> when html sets one (frankenweb.envelope.normalise)."""
    return normalise.absolute_links(markdown, convert_mod.base_url(html, page_url))


def _is_html(content_type: str) -> bool:
    ct = content_type.lower()
    return not ct or "html" in ct


def convert(
    reply: EngineReply, main: MainContent | None, converter: Converter | None = None
) -> tuple[str, str, str]:
    """(title, markdown, html the judge should look at); convert_blocks without the
    blocks."""
    return convert_blocks(reply, main, converter)[:3]


def convert_blocks(
    reply: EngineReply,
    main: MainContent | None,
    converter: Converter | None = None,
    warnings: list[str] | None = None,
    *,
    keep_duplicates: bool = False,
) -> tuple[str, str, str, list[Block]]:
    """(title, markdown, html the judge should look at, generic blocks) for a text reply.

    HTML goes through the main-content step and the converter
    (frankenweb.envelope.convert), which also gives the generic blocks; Markdown from
    Markdown-only engines goes through the normaliser; JSON, XML, feeds and plain
    text come back as they are (pretty JSON).
    """
    if reply.html and _is_html(reply.content_type):
        if main is None and converter is None:
            return "", "", reply.html, []
        got = convert_mod.html_to_markdown(reply.html, reply.final_url, main, converter)
        if warnings is not None:
            warnings.extend(got.warnings)
        blocks = list(got.blocks)
        if "product_main" in reply.html:
            from .routes.product_facts import detail_price

            if product := detail_price(reply.html):
                blocks.append(product)
        return got.title, got.markdown, reply.html, blocks
    if reply.markdown and not reply.html:
        to_md = converter.convert if converter is not None else None
        md = normalise.normalise(
            reply.markdown, reply.final_url, to_md, warnings, dedup=not keep_duplicates
        )
        return "", md, "", blocks_mod.markdown_tables(md, warnings)
    text = reply.html
    if not text and reply.raw is not None:
        text = reply.raw.decode("utf-8", errors="replace")
    if "json" in reply.content_type.lower():
        try:
            text = json.dumps(json.loads(text), indent=1, ensure_ascii=False)
        except ValueError:
            pass
    return "", text, "", []


def _oversized(reply: EngineReply) -> bool:
    return (
        reply.status == "too_large"
        or len(reply.raw or b"") > budget.MAX_BYTES
        or len(reply.html or reply.markdown) > budget.MAX_BYTES
    )


def _conversion_page(reply: EngineReply, mask: logs.CookieMask | None) -> EngineReply:
    """Only the selected body and sanitized metadata go to the conversion subprocess."""
    page = replace(
        reply,
        captured=[],
        error="",
        redirect_to="",
        markdown="" if reply.html else reply.markdown,
        raw=None if reply.html or reply.markdown else reply.raw,
    )
    # Some object stores serve plain text under the generic binary MIME.
    # Document and binary sniffing runs first. Verify the whole file too.
    if (
        page.raw
        and page.content_type.partition(";")[0].strip().lower()
        in ("binary/octet-stream", "application/octet-stream")
        and urlsplit(page.final_url).path.lower().endswith(".txt")
        and not re.search(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]", page.raw)
    ):
        try:
            page.raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            page.content_type = "text/plain; charset=utf-8"
    if mask is None:
        return page
    # Check the original bytes too. A replacement can shrink the page.
    budget.check_size(page.html or page.markdown)
    clean = mask.for_conversion
    raw = page.raw
    if raw is not None:
        raw = clean(raw.decode("utf-8", errors="replace")).encode()
        if len(raw) > budget.MAX_BYTES:
            raise budget.LimitExceeded
    masked = replace(
        page,
        html=clean(page.html),
        markdown=clean(page.markdown),
        raw=raw,
        final_url=clean(page.final_url),
        content_type=clean(page.content_type),
    )
    budget.check_size(masked.html or masked.markdown)
    return masked


type _PageRead = tuple[
    str,
    str,
    list[Block],
    list[str],
    judge.Verdict,
    extraction_mod.PageExtraction | None,
    payloads.Discovery,
    convert_mod.Converted | None,
]


def _read_page(
    reply: EngineReply,
    main: MainContent | None,
    converter: Converter | None,
    shape: judge.StepShape,
    thresholds: judge.Thresholds,
    keep_duplicates: bool,
    intent: extraction_mod.Intent,
    discover_payloads: bool,
    site: Site | None,
) -> _PageRead:
    warnings: list[str] = []
    discovery = payloads.Discovery()
    try:
        budget.check_size(reply.html or reply.markdown)
        report = None
        if shape != "document" and reply.html and _is_html(reply.content_type):
            observed = tuple(reply.captured)
            hint = site.files_container if site and site.matches(reply.final_url) else ""
            report = extraction_mod.inspect_html(
                reply.html, reply.final_url, intent, observed, files_container=hint
            )
            if (
                report.page.kind == "access_barrier"
                and reply.http_status not in judge.FINAL_STATUSES
            ):
                verdict = judge.Verdict("challenge", report.page.reasons[0])
                return "", "", [], warnings, verdict, report, discovery, None
            discovery = _discover_payloads(reply, report, observed, discover_payloads)
            if reply.status == "ok" and reply.http_status not in judge.FINAL_STATUSES:
                from .routes.ebay import read_page

                if ebay := read_page(reply.html, reply.final_url):
                    title, md = ebay
                    budget.check_size(md)
                    verdict = judge.Verdict("ok", "read eBay page details")
                    return title, md, [], warnings, verdict, report, discovery, None
                from .routes.rtings import read_review

                if converter is not None and (review := read_review(reply.html, reply.final_url)):
                    page = replace(reply, html=review.html, captured=[])
                    title, md, _, blocks = convert_blocks(page, None, converter, warnings)
                    budget.check_size(md)
                    if review.free_left:
                        warnings.append(f"RTINGS: {review.free_left}")
                    report = replace(
                        extraction_mod.inspect_html(review.html, reply.final_url, intent),
                        unread=review.unread,
                    )
                    verdict = judge.Verdict("ok", "read RTINGS review")
                    return title, md, blocks, warnings, verdict, report, discovery, None
                if extraction_mod.is_rtings_review(reply.final_url):
                    # Keep the whole page when there is no filled-in review to select.
                    main = None
                if converter is not None and (
                    search := convert_mod.toyota_product_search(
                        reply.html, reply.final_url, converter
                    )
                ):
                    page_result, items = search
                    md = page_result.markdown
                    budget.check_size(md)
                    if judge.looks_blocked(md, reply.html):
                        verdict = judge.Verdict("challenge", "challenge page")
                    elif items is None:
                        verdict = judge.Verdict(
                            "shell", "Toyota product search results did not load"
                        )
                    else:
                        verdict = judge.Verdict("ok", "read Toyota product search results")
                    report = None
                    if items is not None:
                        listing = extraction_mod.Classification(
                            "listing", "medium", ("WooCommerce product search",)
                        )
                        entries = extraction_mod.Observation(
                            tuple(extraction_mod.Entry(name, href) for name, href in items),
                            "html:product search loop" if items else "html:empty results",
                        )
                        report = extraction_mod.assess(listing, intent, {"entries": [entries]})
                    return (
                        page_result.title,
                        md,
                        list(page_result.blocks),
                        list(page_result.warnings),
                        verdict,
                        report,
                        discovery,
                        None,
                    )
        elif shape != "document" and reply.markdown:
            page = extraction_mod.Classification("unknown", "low", ("HTML structure unavailable",))
            report = extraction_mod.assess(page, intent, {})
        if reply.status != "ok":
            return (
                "",
                "",
                [],
                warnings,
                judge.judge(reply, "", reply.html, shape, thresholds),
                report,
                discovery,
                None,
            )
        title, md, html, blocks = convert_blocks(
            reply, main, converter, warnings, keep_duplicates=keep_duplicates
        )
        budget.check_size(md)
        unloaded = ""
        if reply.html and _is_html(reply.content_type):
            from .routes import product_facts

            product = report.product if report else {}
            if table := product_facts.price_table(
                reply.html, reply.final_url, md, product_page=bool(product)
            ):
                blocks.append(table)
            else:
                unloaded = product_facts.unloaded_list(reply.html)
            facts = product_facts.ld_product(product)
            price = report.fields.get("price") if report else None
            variant = report.fields.get("variant") if report else None
            # The page itself can contradict the price in its metadata, or not say which
            # variant it is for. A lowest price is no price field: its note says so.
            doubtful = (
                (price is not None and price.state in ("conflicting", "unavailable"))
                or (variant is not None and variant.state == "conflicting")
                or bool(
                    facts
                    and facts.price
                    and not facts.prices
                    and price
                    and price.state != "present"
                )
            )
            if facts and facts.price and doubtful:
                facts = None
            if not any(isinstance(block, ProductFacts) for block in blocks):
                if report:
                    facts = product_facts.with_ratings(facts, report.ratings)
                if facts:
                    blocks.append(facts)
        readable_article = bool(
            report and report.page.kind == "article" and report.page.confidence == "high"
        )
        verdict = judge.judge(
            reply, md, html, shape, thresholds, ignore_login_prompt=readable_article
        )
        if unloaded and verdict.kind in ("ok", "thin", "shell") and not verdict.redirect:
            verdict = judge.Verdict("shell", unloaded)
        recovered_shell = None
        if (
            shape == "rendered"
            and verdict.kind == "shell"
            and not verdict.redirect
            and not judge.loading_shell(md)
            and main is not None
            and converter is not None
            and reply.html
            and _is_html(reply.content_type)
            and (
                candidate := convert_mod.recover_rendered_main(html, reply.final_url, converter, md)
            )
        ):
            recovered_verdict = judge.judge(
                reply,
                candidate.markdown,
                html,
                shape,
                thresholds,
                ignore_login_prompt=readable_article,
            )
            if recovered_verdict.kind == "ok":
                title, md, verdict = candidate.title, candidate.markdown, recovered_verdict
                blocks.extend(block for block in candidate.blocks if block not in blocks)
                warnings.extend(note for note in candidate.warnings if note not in warnings)
            elif (
                recovered_verdict.kind == "shell"
                and not recovered_verdict.redirect
                and not judge.loading_shell(candidate.markdown)
                and len(candidate.markdown) > len(md)
            ):
                recovered_shell = candidate
        if (
            verdict.kind == "thin"
            and not verdict.free_only
            and not verdict.incomplete_render
            and report
            and not report.gaps
            and report.ready is None
            and report.page.kind == "resource"
            and (identity := report.fields.get("identity"))
            and isinstance(identity.value, str)
            and (files := report.fields.get("files"))
            and isinstance(records := files.value, tuple)
            and records
            and all(
                isinstance(record, extraction_mod.ResourceFile) and record.href
                for record in records
            )
            and any(
                item.source
                in {"html:download records", "html:download links named in distribution"}
                for item in files.observations
            )
        ):
            verdict = judge.Verdict("ok", "resolved named download links")
        if (
            verdict.kind == "ok"
            and report
            and report.page.kind == "unknown"
            and judge.empty_script_mount(html)
        ):
            page = replace(report.page, reasons=("empty scripted app mount",))
            report = extraction_mod.assess(
                page, intent, {}, ("body", "main p, article p, #app p, #root p")
            )
            verdict = judge.Verdict("shell", page.reasons[0])
        if verdict.kind in ("ok", "thin", "shell") and "__YOULA_STATE__" in html:
            from .routes.youla import listing_details

            if details := listing_details(html, reply.final_url, md):
                md = _below_title(md, details)
                budget.check_size(md)
        if report and (scores := report.ratings.markdown):
            md = _below_title(md, scores)
            if recovered_shell:
                recovered_shell = replace(
                    recovered_shell, markdown=_below_title(recovered_shell.markdown, scores)
                )
        return title, md, blocks, warnings, verdict, report, discovery, recovered_shell
    except budget.LimitExceeded, MemoryError:
        raise
    except Exception as exc:
        # Only frame names and type may cross the boundary for diagnostics.
        frames = " ".join(frame.name for frame in traceback.extract_tb(exc.__traceback__))
        raise _ConversionError(f"{type(exc).__name__} {frames}") from None


def _below_title(md: str, lines: str) -> str:
    """md with lines above its text, but under the page title when md starts with it."""
    title, _, rest = md.partition("\n") if md.startswith("# ") else ("", "", md)
    return "\n\n".join(part for part in (title, lines, rest.lstrip("\n")) if part)


def _inspect_route(
    page: EngineReply,
    intent: extraction_mod.Intent,
    evidence: dict[extraction_mod.FieldName, list[extraction_mod.Observation]],
    public: bool,
) -> tuple[extraction_mod.PageExtraction, payloads.Discovery]:
    observations = tuple(page.captured[:32]) if public else ()
    report = extraction_mod.inspect_html(page.html, page.final_url, intent, observations, evidence)
    if report.page.kind == "access_barrier":
        return report, payloads.Discovery()
    return report, _discover_payloads(page, report, observations, public)


def _discover_payloads(
    page: EngineReply,
    report: extraction_mod.PageExtraction,
    observations: tuple[Captured, ...],
    public: bool,
) -> payloads.Discovery:
    files = report.fields.get("files")
    records = files.value if files else None
    links = (
        tuple(record.href for record in records if isinstance(record, extraction_mod.ResourceFile))
        if isinstance(records, tuple)
        else ()
    )
    return payloads.discover(
        page.html,
        page.final_url,
        observations,
        capture_limited=page.capture_limited or len(page.captured) > 32,
        named_links=links,
        inventory=public,
    )


class _ConversionError(RuntimeError):
    pass


# ---------------------------------------------------------------- the guard


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


# The caller's answer to a spending question (S2.3: asked of the calling MCP session).
# In: the question to show; out: the caller's decision.
type Approver = Callable[[str], Awaitable[Decision]]


@dataclass(frozen=True)
class RequestOpts:
    """What one caller asks of one request. Core.fetch passes it to Runner.run, which
    passes it to every engine call (_call) and to the guard (GuardRequest.opts).

    One type for every lane: a lane that needs a new per-request input adds a field
    here, with a default, instead of a keyword argument on run, fetch and _call. The
    timeout stays a separate argument. Fields nothing reads yet are typed now, so
    S2.2 to S2.4 build on one shape.
    """

    # An explicit wait from the caller (S2.2 routes). Passed into the engines'
    # FetchOpts and BrowserOpts; skipping http on an explicit wait is S2.2's.
    wait: PageWait | None = None
    # The name of a configured site session (S2.3). A name only: never cookies or
    # tokens, which stay in the session store, in memory.
    session: str = ""
    # Bypass the cache (S2.3).
    fresh: bool = False
    # OCR scanned documents (S2.3: the docs step and the cache key).
    ocr: bool = False
    # A decoded page request can only read the exact eligible cache entry.
    cursor: Cursor | None = None
    # Who answers a spending question for this request (S2.3). None: nobody can be
    # asked, the guard decides alone. Not compared, not in repr.
    approver: Approver | None = field(default=None, repr=False, compare=False)
    # Internal corpus policy for sites where another attempt risks a longer block.
    stop_on_block: bool = False
    # A client with selectable deduplication needs the complete Markdown in cache.
    keep_duplicates: bool = False
    # Internal callers can require more evidence than the default page contract.
    intent: extraction_mod.Intent | None = None


@dataclass(frozen=True)
class GuardRequest:
    """One paid or metered call: what the guard is asked about, then told the cost of."""

    url: str
    step: str
    engine_id: str
    cost: str  # the slot's cost class (an engine on the paid step is asked whatever it is)
    # The credits the call is expected to cost. None: unknown. No engine or config
    # gives an estimate yet; S2.3 may add one.
    estimate: float | None = None
    opts: RequestOpts = field(default_factory=RequestOpts)


class Guard(Protocol):
    """The spending guard (S2.3). Asked before any paid or metered engine runs, and
    told afterwards what the call cost.

    Every allow() that allows is followed by exactly one spent() for the same request
    object once the engine call is over, before the page is judged. credits is the
    reply's credits, or None when the call raised (its cost is unknown). A denied
    request gets no spent(). The guard may return the amount actually charged,
    including the reservation retained when the cost was unknown.
    """

    async def allow(self, req: GuardRequest) -> Decision: ...

    async def spent(self, req: GuardRequest, credits: float | None) -> float | None: ...


class DenyAll:
    """Until S2.3 lands: no paid or metered engine ever runs."""

    async def allow(self, req: GuardRequest) -> Decision:
        return Decision(False, "paid steps are off: no spending guard yet")

    async def spent(self, req: GuardRequest, credits: float | None) -> None:
        return None


# ---------------------------------------------------------------- the runner


def paid_last(steps: tuple[str, ...] | list[str]) -> list[str]:
    """The steps in their configured order, except that paid always runs last.

    A chain, a site rule or FETCH_TIERS may name paid anywhere; it still runs only
    after every free step, so only when no free step returned the page. A chain of
    paid alone stays valid."""
    return [s for s in steps if s != "paid"] + [s for s in steps if s == "paid"]


@dataclass
class Slot:
    """An engine as the chain sees it. Fails closed: with no cost given it counts as
    paid, so the guard is asked before it runs."""

    engine: Any
    cost: str = "paid"


@dataclass
class Attempt:
    step: str
    engine: str  # "" when no engine ran
    outcome: judge.Outcome
    wall_s: float = 0.0
    reason: str = ""  # counts, codes and type names; a route's may name a path, no query

    cost_class: CostClass = "free"
    credits: float = 0.0

    def label(self) -> str:
        return f"{self.step}: {self.outcome}" + (f" ({self.reason})" if self.reason else "")

    def stats(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "engine": self.engine,
            "outcome": self.outcome,
            "wall_s": round(self.wall_s, 3),
        }


def total_cost(attempts: list[Attempt]) -> tuple[CostClass, float]:
    """Include unsuccessful calls. The most expensive class describes the request."""
    classes = {a.cost_class for a in attempts}
    cost: CostClass = "paid" if "paid" in classes else "metered" if "metered" in classes else "free"
    return cost, sum(a.credits for a in attempts)


@dataclass
class _Got:
    step: str
    slot_id: str
    reply: EngineReply
    title: str
    markdown: str
    verdict: judge.Verdict
    blocks: list[Block]
    extraction: extraction_mod.PageExtraction | None
    discovered: payloads.Discovery


@dataclass
class ChainResult:
    status: Status
    step: str = ""  # the step that decided the result (the winner for the corpus)
    engine_id: str = ""
    engine_version: str = ""
    final_url: str = ""
    content_type: str = ""
    title: str = ""
    markdown: str = ""
    attempts: list[Attempt] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    credits: float = 0.0
    cost_class: CostClass = "free"
    # Set by the core for an answer from the cache: no step ran for this call.
    from_cache: bool = False
    cache_age_s: float | None = None
    cache_ref: str | None = None  # exact Hit.ref returned by the read or write
    no_cache: bool = False  # a route can veto caching even on a successful handover
    cache_variant: str = ""  # "session" for a route's signed-in sheet
    blocks: list[Block] = field(default_factory=list)
    html: str = field(default="", repr=False)  # the winner's page HTML (route enrichment)
    extraction: extraction_mod.PageExtraction | None = field(default=None, repr=False)
    discovered: payloads.Discovery = field(default_factory=payloads.Discovery, repr=False)
    attachment: payloads.Candidate | None = field(default=None, repr=False)

    @property
    def tiers_tried(self) -> list[str]:
        return [a.label() for a in self.attempts]


NO_RECOVERY = "Recovery stopped: no eligible action for required evidence"
_UNRESOLVED = "Required evidence unresolved: "


def _apply_evidence(result: ChainResult, opts: RequestOpts) -> None:
    report = result.extraction
    if result.status in {"ok", "partial"} and report and report.unread:
        # A warning only: it asks no further step to load the page.
        result.status = "partial"
        if report.unread not in result.warnings:
            result.warnings.append(report.unread)
    if (
        result.status not in {"ok", "partial"}
        or not report
        or not report.gaps
        or (opts.intent is None and report.page.kind == "unknown" and not report.ready)
    ):
        return
    useful = any(evidence.state == "present" for evidence in report.fields.values()) or (
        bool(result.markdown.strip()) and (report.page.kind != "unknown" or report.ready is None)
    )
    result.status = "partial" if useful else "error"
    result.warnings.append(
        _UNRESOLVED + ", ".join(f"{name} ({report.fields[name].state})" for name in report.gaps)
    )


def _add_facts(result: ChainResult, opts: RequestOpts, found: extraction_mod.RouteFacts) -> None:
    """Count what a route found in the page the chain returned, and judge it again."""
    if opts.intent is None or result.extraction is None or not found:
        return
    result.extraction = extraction_mod.add_facts(result.extraction, found)
    result.warnings = [note for note in result.warnings if not note.startswith(_UNRESOLVED)]
    if not result.extraction.gaps and NO_RECOVERY in result.warnings:
        # Only the missing evidence made this page partial.
        result.warnings.remove(NO_RECOVERY)
        result.status = "ok"
    _apply_evidence(result, opts)


class Pacer(Protocol):
    """pacing.Pacer: wait for a site's turn before a request leaves this machine."""

    async def wait(self, url: str) -> float: ...


class Runner:
    def __init__(
        self,
        chains: Chains,
        engines: dict[str, Slot],
        main: MainContent | None,
        guard: Guard | None = None,
        health: dict[str, dict] | None = None,
        thresholds: judge.Thresholds | None = None,
        env: Mapping[str, str] | None = None,
        converter: Converter | None = None,
        mask: logs.CookieMask | None = None,
        routes: Mapping[str, Route] | None = None,
        sessions: SessionStore | None = None,
        pacer: Pacer | None = None,
        resolved: Session | SessionError | None = None,
    ) -> None:
        self.routes = dict(routes or {})
        self.sessions = sessions
        self.resolved = resolved
        self.chains = chains
        self.pacer = pacer
        self.mask = mask
        self.engines = engines
        for role, engine in (("main_content", main), ("converter", converter)):
            if engine is not None and any(
                slot.engine is engine and slot.cost in PAID_COSTS for slot in engines.values()
            ):
                raise ChainError(f"convert.{role}: paid or metered engine")
        self.main = main
        self.converter = converter
        self.guard = guard or DenyAll()
        self.health = health if health is not None else {}
        self.thresholds = thresholds or judge.Thresholds()
        self.env = os.environ if env is None else env

    async def convert_page(self, html: str, url: str, *, timeout_s: float) -> convert_mod.Converted:
        """RouteContext callback for a full page. Keep title, body and generic blocks
        together so a route can append its own typed facts without converting twice.
        """
        deadline = time.monotonic() + timeout_s

        def convert() -> convert_mod.Converted:
            budget.check_size(html)
            clean = self.mask.for_conversion if self.mask else None
            job = bind(
                convert_mod.html_to_markdown,
                clean(html) if clean else html,
                clean(url) if clean else url,
                self.main,
                self.converter,
            )
            return budget.run(job, deadline - time.monotonic())

        return await asyncio.to_thread(convert)

    def _slots(self, step: Step, site: Site | None) -> tuple[list[str], list[Attempt]]:
        ids = list(step.engines)
        if step.name == "browser" and site and site.browser:
            ids = [site.browser]
        if not ids:
            return [], [Attempt(step.name, "", "skipped", reason="no engine plays this step")]
        if step.name == "docs":
            # Preserve parser order. Account for an absent fallback only if reached.
            return ids, []
        loaded = [i for i in ids if i in self.engines]
        skipped = [
            Attempt(step.name, i, "skipped", reason="engine not loaded")
            for i in ids
            if i not in loaded
        ]
        up = [i for i in loaded if self.health.get(i, {}).get("ok") is not False]
        return up + [i for i in loaded if i not in up], skipped

    def _proxy(self, step: Step) -> str | None:
        if step.proxy and step.proxy.startswith("env:"):
            return self.env.get(step.proxy[4:], "").strip() or None
        return step.proxy

    async def _pace(self, slot: Slot, url: str) -> None:
        """Wait for this site's turn when the call leaves from this machine."""
        if self.pacer is not None and slot.cost not in REMOTE_COSTS:
            await self.pacer.wait(url)

    async def read_linked_payload(
        self, url: str, attempts: list[Attempt], opts: RequestOpts, current: Callable[[], bool]
    ) -> tuple[EngineReply | None, str, str]:
        """One guarded transfer through an HTTP slot that supports public address pinning."""
        plan, site = self.chains.plan(url)
        step = self.chains.steps["http"]
        if "http" not in plan.steps or step.proxy or (site and (site.route or site.session)):
            return None, "", "Payload access is restricted by the site policy"
        for eid in step.engines:
            slot = self.engines.get(eid)
            if (
                slot is None
                or not isinstance(slot.engine, Fetcher)
                or "public_payload" not in slot.engine.caps
            ):
                continue
            if not current():
                return None, "", "Payload expired"
            guarded = None
            if slot.cost in PAID_COSTS:
                guarded = GuardRequest(url, "http", eid, slot.cost, opts=opts)
                decision = await self.guard.allow(guarded)
                if not decision.allowed:
                    attempts.append(Attempt("http", eid, "skipped", reason=decision.reason))
                    return None, "", decision.reason or "Payload spending refused"
            attempt = Attempt("http", eid, "error")
            attempts.append(attempt)
            if slot.cost in {"paid", "metered", "free-remote"}:
                attempt.cost_class = slot.cost
            started = time.monotonic()
            credits = None
            try:
                async with asyncio.timeout(15):
                    if not current():
                        return None, "", "Payload expired"
                    host = urlsplit(url).hostname
                    if not host or "." not in host or host.endswith("."):
                        return None, "", "Payload address is not public"
                    loop = asyncio.get_running_loop()
                    records = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
                    if not addresses or any(
                        not ip.is_global or ip.is_multicast for ip in addresses
                    ):
                        return None, "", "Payload address is not public"
                    await self._pace(slot, url)
                    if not current():
                        return None, "", "Payload expired"
                    reply = await slot.engine.fetch(
                        url,
                        FetchOpts(
                            timeout_s=15,
                            max_bytes=payloads.MAX_BODY,
                            want=frozenset({"raw"}),
                            follow_redirects=False,
                            public_address=str(addresses[0]),
                        ),
                    )
                    credits = reply.credits
                if (
                    reply.status != "ok"
                    or reply.http_status != 200
                    or reply.final_url != url
                    or not reply.public
                    or _oversized(reply)
                    or len(reply.raw or b"") > payloads.MAX_BODY
                ):
                    return None, "", "Public payload unavailable or transfer limit reached"
                attempt.outcome = "ok"
                return reply, eid, ""
            except Exception:  # noqa: BLE001 - diagnostics must not include a URL
                return None, "", "Payload transfer failed"
            finally:
                attempt.wall_s = time.monotonic() - started
                if guarded is not None:
                    charged = await self.guard.spent(guarded, credits)
                    amount = charged if charged is not None else credits
                    if (
                        isinstance(amount, int | float)
                        and not isinstance(amount, bool)
                        and math.isfinite(amount)
                    ):
                        attempt.credits = max(0.0, amount)
        return None, "", "No eligible HTTP engine for this payload"

    async def parse_payload_pdf(
        self, url: str, body: bytes, attempts: list[Attempt]
    ) -> tuple[str, str]:
        """Use one local document parser on a verified public PDF already in hand."""
        if judge.signature_kind(body[: judge.SNIFF_BYTES], url) != "pdf":
            return "", "opaque"
        for eid in self.chains.steps["docs"].engines:
            slot = self.engines.get(eid)
            if slot is None or slot.cost != "free" or not isinstance(slot.engine, DocParser):
                continue
            started = time.monotonic()
            attempt = Attempt("docs", eid, "error")
            attempts.append(attempt)
            try:
                async with asyncio.timeout(10):
                    reply = await slot.engine.parse(
                        body, "application/pdf", url, ParseOpts(timeout_s=10)
                    )
                if reply.status == "ok" and len(reply.markdown) <= payloads.MAX_BODY:
                    text = payloads.safe_text(reply.markdown.encode())
                    if text:
                        attempt.outcome = "ok"
                        return text, eid
            except Exception as exc:  # noqa: BLE001 - diagnostics must not include document text
                attempt.reason = type(exc).__name__
            finally:
                attempt.wall_s = time.monotonic() - started
            break
        return "", "opaque"

    async def _call(
        self,
        step: Step,
        slot: Slot,
        url: str,
        timeout_s: float,
        proxy: str | None,
        doc_bytes: EngineReply | None,
        opts: RequestOpts | None = None,
        cookies: Cookies | None = None,
        deadline: float | None = None,
        recovery_selector: str = "",
        recovery_bytes: int = budget.MAX_BYTES,
        recovery_probe: Callable[[str, str, tuple[Captured, ...], float], Awaitable[bool]]
        | None = None,
        wait_for_redirect: bool = False,
    ) -> EngineReply:
        opts = opts or RequestOpts()
        wait = opts.wait
        eng = slot.engine
        # A session's cookies go to engines on this machine only, never to a paid,
        # metered or remote engine (they would leave with the request).
        if step.name == "docs" and isinstance(eng, DocParser):
            if doc_bytes is None or doc_bytes.raw is None:  # run() checks before the call
                raise RuntimeError("the docs step ran without document bytes")
            parse_opts = ParseOpts(timeout_s=timeout_s, ocr=opts.ocr)
            return await eng.parse(
                doc_bytes.raw, doc_bytes.content_type, doc_bytes.final_url, parse_opts
            )
        await self._pace(slot, url)
        if deadline is not None:
            timeout_s = deadline - time.monotonic()
            if timeout_s <= 0:
                raise TimeoutError
        jar = live_cookies(cookies) or None if cookies and slot.cost not in REMOTE_COSTS else None
        if step.name in RENDERED_STEPS and isinstance(eng, BrowserProvider):
            browser_opts = BrowserOpts(
                timeout_s=timeout_s,
                proxy=proxy,
                wait=wait,
                cookies=jar,
                public_payloads=not cookies and not proxy and not opts.session,
                recovery_selector=recovery_selector,
                max_bytes=recovery_bytes,
                recovery_probe=recovery_probe,
                redirect_probe=(
                    judge.may_wait_for_redirect if wait_for_redirect and wait is None else None
                ),
            )
            return await eng.run_page(url, browser_opts)
        if isinstance(eng, Fetcher):
            from .routes.amazon import product_headers

            want = frozenset({"raw"}) if step.name == "docs" else frozenset({"html"})
            fetch_opts = FetchOpts(
                timeout_s=timeout_s,
                proxy=proxy,
                wait=wait,
                want=want,
                cookies=jar,
                headers=product_headers(url),
            )
            return await eng.fetch(url, fetch_opts)
        raise TypeError(f"{type(eng).__name__} cannot play the {step.name} step")

    async def _read_markdown(
        self,
        slot: Slot,
        alternate: str,
        timeout_s: float,
        read: Callable[[EngineReply], _PageRead],
    ) -> tuple[EngineReply, _PageRead] | None:
        """A public alternate is optional. A failure leaves the HTML verdict in force."""
        try:
            await self._pace(slot, alternate)
            other = await slot.engine.fetch(
                alternate, FetchOpts(timeout_s=timeout_s, follow_redirects=False)
            )
        except Exception:
            return None
        if (
            other.status != "ok"
            or other.http_status != 200
            or other.cloudflare_challenge
            or other.content_type.partition(";")[0].strip().lower() != "text/markdown"
            or _oversized(other)
            or not (other.html or other.markdown).strip()
        ):
            return None
        # HTTP engines put text in html. Use the Markdown path to resolve links.
        reply = EngineReply(
            "ok", 200, alternate, other.content_type, markdown=other.html or other.markdown
        )
        try:
            page = await asyncio.to_thread(budget.run, bind(read, reply), timeout_s)
        except budget.LimitExceeded, _ConversionError:
            return None
        _, _, _, _, verdict, *_ = page
        return (reply, page) if verdict.kind == "ok" else None

    async def _bytes(
        self,
        url: str,
        deadline: float,
        proxy: str | None,
        attempts: list[Attempt],
        opts: RequestOpts | None = None,
        cookies: Cookies | None = None,
    ) -> EngineReply | None:
        """A document's bytes for a DocParser, through a free fetcher of the http step.

        Recorded as an http attempt, so the stats row lists the call. A paid or metered
        fetcher is never used for this: the guard is asked only for whole steps. A 404
        or 410 is returned as it is (status not_found): the caller stops the chain. So
        is a timed-out transfer that named a document (cut_document set).
        """
        wait = (opts or RequestOpts()).wait
        local_only = "docling" in self.chains.steps["docs"].engines
        for eid in self.chains.steps["http"].engines:
            slot = self.engines.get(eid)
            if slot is None or slot.cost in PAID_COSTS or not isinstance(slot.engine, Fetcher):
                continue
            if local_only and slot.cost != "free":
                continue
            started = time.monotonic()
            try:
                await self._pace(slot, url)
                timeout_s = deadline - time.monotonic()
                if timeout_s <= 0:
                    raise TimeoutError
                fetch_opts = FetchOpts(
                    timeout_s=timeout_s,
                    proxy=proxy,
                    wait=wait,
                    want=frozenset({"raw"}),
                    cookies=live_cookies(cookies) or None
                    if cookies and slot.cost not in REMOTE_COSTS
                    else None,
                )
                reply = await slot.engine.fetch(url, fetch_opts)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the parser step fails, the chain goes on
                attempts.append(
                    Attempt("http", eid, "error", time.monotonic() - started, type(exc).__name__)
                )
                if local_only and isinstance(exc, (PermissionError, TimeoutError)):
                    return None
                continue
            wall = reply.wall_s or (time.monotonic() - started)
            if reply.cut_document is not None:
                # The transfer ran out after the document was identified: its cut
                # bytes are never parsed, and no other fetcher downloads it again.
                late = time.monotonic() >= deadline
                reason = "document deadline" if late else "document timeout"
                attempts.append(Attempt("http", eid, "error", wall, reason))
                return reply
            if reply.status == "not_found" or reply.http_status in judge.FINAL_STATUSES:
                code = reply.http_status or 404
                attempts.append(Attempt("http", eid, "not_found", wall, f"HTTP {code}"))
                return replace(reply, status="not_found")
            if _oversized(reply):
                attempts.append(Attempt("http", eid, "error", wall, "response size limit"))
                return replace(reply, status="too_large")
            ok = reply.raw is not None and reply.status == "ok"
            outcome: judge.Outcome = (
                "document" if ok else "blocked" if reply.status == "blocked" else "error"
            )
            if ok:
                reason = "bytes for the docs step"
            elif reply.http_status is not None:
                reason = f"no bytes (HTTP {reply.http_status})"
            else:
                reason = reply.transport_failure or "engine returned no document bytes"
            attempts.append(Attempt("http", eid, outcome, wall, reason))
            if local_only and (reply.status == "blocked" or reply.http_status in (401, 403, 429)):
                return replace(reply, status="blocked")
            if ok:
                return reply
        return None

    async def run(
        self,
        url: str,
        timeout_s: float = 15.0,
        attempts: list[Attempt] | None = None,
        opts: RequestOpts | None = None,
        cookies: Cookies | None = None,
    ) -> ChainResult:
        """Run the chain for one URL. attempts, when given, is filled as steps run, so a
        caller still has them when the run raises. opts: what the caller asked of this
        request; it reaches every engine call and the guard. cookies: the session the
        core resolved for this URL (sessions.SessionStore.cookies_for), in memory only;
        they reach free engines on this machine, never a paid, metered or remote one."""
        opts = opts or RequestOpts()
        attempts = [] if attempts is None else attempts
        started = time.monotonic()
        site = self.chains.site_for(url)
        if judge.document_url(url) and (site is None or site.chain != ()):
            site = None
        route = self.routes.get(site.route) if site and site.route else None
        if site is None or not site.route:
            return await self._chain(url, timeout_s, attempts, opts, cookies=cookies)
        # A fallback step has no site session. It cannot populate the cache
        # for a configured session, including after a route timeout or crash.
        session = opts.session or site.session
        skip_cache = bool(session and self.sessions and self.sessions.configured(session))
        if route is None:
            attempts.append(
                Attempt(f"route:{site.route}", "", "skipped", reason="route not loaded")
            )
            if site.chain == ():
                return self._route_only(site.route, None, url, attempts)
            res = await self._chain(url, timeout_s, attempts, opts)
            res.no_cache |= skip_cache
            return res
        ctx = self._route_context(route, site, url, timeout_s, opts)
        done = await self._run_route(route, ctx, url, attempts) if ctx else None
        if ctx is None:
            attempts.append(
                Attempt(f"route:{route.name}", "", "skipped", reason="no free engine for the route")
            )
        if done is not None and done.cut_document is not None:
            # The route identified a document whose transfer ran out: the request
            # ends here, like the same cut in the chain, before any fallback step.
            late = time.monotonic() >= started + timeout_s
            reason = "document deadline" if late else "document timeout"
            attempts[-1].reason = reason
            slot = self.engines.get(done.engine_id)
            return ChainResult(
                "error",
                step=f"route:{route.name}",
                engine_id=done.engine_id,
                engine_version=getattr(slot.engine, "version", "") if slot else "",
                final_url=url,
                attempts=attempts,
                warnings=[*done.warnings, reason],
            )
        if done is not None and done.status in ("ok", "partial"):
            result = self._route_result(route, done, url, attempts)
            evidence = (
                extraction_mod.route_facts(route.name, done.blocks, done.evidence)
                if opts.intent is not None
                else done.evidence
            )
            if done.evidence_page is not None:
                remaining = timeout_s - (time.monotonic() - started)
                job = bind(
                    _inspect_route,
                    done.evidence_page,
                    opts.intent or extraction_mod.Intent(),
                    evidence,
                    not session,
                )
                try:
                    result.extraction, result.discovered = await asyncio.to_thread(
                        budget.run, job, remaining
                    )
                except budget.LimitExceeded:
                    if opts.intent is not None:
                        result.status = "partial"
                        result.warnings.append("Route evidence exceeded the conversion limit")
                else:
                    if result.extraction.page.kind == "access_barrier":
                        reason = result.extraction.page.reasons[0]
                        attempts[-1].outcome, attempts[-1].reason = "blocked", reason
                        return replace(
                            result,
                            status="blocked",
                            title="",
                            markdown="",
                            blocks=[],
                            warnings=[reason],
                            no_cache=True,
                        )
                    if opts.intent is not None:
                        _apply_evidence(result, opts)
            elif opts.intent is not None:
                result.extraction = extraction_mod.assess_route(opts.intent, evidence)
                _apply_evidence(result, opts)
            return result
        if done is not None and done.status == "final":
            return self._route_result(route, done, url, attempts)
        if site.chain == () or opts.stop_on_block:
            # A corpus shop probe cannot retry an inconclusive load through
            # generic fallback or enrichment, even when the route timed out.
            # chain = []: only the route may answer (AliExpress: any other step would
            # return the logged-out page, whose prices are new-shopper prices).
            return self._route_only(route.name, done, url, attempts)
        res = await self._chain(
            url,
            timeout_s,
            attempts,
            opts,
            skip=done.tried if done else frozenset(),
            blocked=done is not None and done.status == "blocked",
        )
        res.no_cache |= skip_cache
        if done is not None:
            res.warnings[:0] = done.warnings
            res.no_cache = res.no_cache or done.no_cache
        from .routes.base import Enricher

        # A document identified on a cut transfer ends the request: a partial page
        # kept from an earlier step is returned as it is, with no further fetch.
        identified = not DOCUMENT_STOPS.isdisjoint(res.warnings)
        if (
            ctx is not None
            and isinstance(route, Enricher)
            and res.html
            and res.status != "error"
            and not identified
        ):
            try:
                async with asyncio.timeout(ctx.timeout_s):
                    extra = await route.enrich(ctx, res.html, res.final_url)
            except TimeoutError:
                res.warnings.append(f"{route.name}: timed out adding page details")
                return res
            if extra is not None:
                found = extraction_mod.route_facts(route.name, extra.blocks, extra.evidence)
                _add_facts(res, opts, found)
                if res.status == "ok" and extra.status == "partial":
                    res.status = "partial"
                res.markdown = "\n".join(filter(None, (extra.markdown, res.markdown)))
                res.blocks[:0] = extra.blocks
                res.warnings.extend(extra.warnings)
                res.no_cache |= extra.no_cache
                res.cache_variant = extra.cache_variant or res.cache_variant
        return res

    # ---------------------------------------------------------------- site routes

    def _free(self, eid: str) -> Any:
        slot = self.engines.get(eid)
        # Routes may send session cookies or captured content to these engines.
        if slot is None or slot.cost != "free":
            return None
        return slot.engine

    def _route_context(
        self, route: Route, site: Site, url: str, timeout_s: float, opts: RequestOpts
    ) -> RouteContext | None:
        """The free engines a route may use, or None when one it needs is missing."""
        from .routes.base import RouteContext

        fetcher_id = next(
            (e for e in self.chains.steps["http"].engines if isinstance(self._free(e), Fetcher)), ""
        )
        browser_id = (
            site.browser
            if site.browser and isinstance(self._free(site.browser), BrowserProvider)
            else ""
        )
        ocr_id = next(
            (
                eid
                for eid in sorted(self.engines)
                if isinstance(self._free(eid), DocParser)
                and "ocr" in getattr(self.engines[eid].engine, "caps", ())
            ),
            "",
        )
        if ("fetcher" in route.needs and not fetcher_id) or (
            "browser" in route.needs and not browser_id
        ):
            return None
        deadline = time.monotonic() + timeout_s

        async def convert(html: str, page_url: str) -> convert_mod.Converted:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise budget.LimitExceeded
            return await self.convert_page(html, page_url, timeout_s=remaining)

        return RouteContext(
            url=route.target(url) or url,
            timeout_s=timeout_s,
            opts=opts,
            fetcher=self._free(fetcher_id) if fetcher_id else None,
            fetcher_id=fetcher_id,
            browser=self._free(browser_id) if browser_id else None,
            browser_id=browser_id,
            ocr=self._free(ocr_id) if ocr_id else None,
            ocr_id=ocr_id,
            sessions=self.sessions,
            resolved=self.resolved,
            pacer=self.pacer,
            session=opts.session or site.session,
            convert=convert,
            mask=self.mask.for_conversion if self.mask else None,
            thresholds=replace(self.thresholds, min_chars=self.chains.plan(url)[0].min_chars),
        )

    async def _run_route(
        self, route: Route, ctx: RouteContext, url: str, attempts: list[Attempt]
    ) -> RouteResult | None:
        """The route's result, recorded as one attempt; None when it raised."""
        from .routes.base import RouteResult

        step = f"route:{route.name}"
        if route.target(url) is None:
            attempts.append(
                Attempt(step, "", "skipped", reason="the route does not read this page")
            )
            return None
        started = time.monotonic()
        try:
            async with asyncio.timeout(ctx.timeout_s) as limit:
                ctx.limit = limit
                done = await route.run(ctx)
                budget.check_size(done.markdown)
        except budget.LimitExceeded:
            done = RouteResult(
                "final",
                ctx.browser_id or ctx.fetcher_id,
                reason="route resource limit",
                no_cache=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a route's bug: the chain still runs
            attempts.append(
                Attempt(
                    step,
                    ctx.browser_id or ctx.fetcher_id,
                    "error",
                    time.monotonic() - started,
                    type(exc).__name__,
                )
            )
            return None
        finally:
            ctx.limit = None
        if done.final_url and done.final_url != url:
            destination = self.chains.site_for(done.final_url)
            if destination and destination.chain == () and destination.route != route.name:
                done = RouteResult(
                    "final",
                    done.engine_id,
                    reason="redirected to a page that requires its site route",
                    no_cache=True,
                )
        outcome: judge.Outcome = {
            "ok": "ok",
            "partial": "partial",
            "failed": "error",
            "blocked": "blocked",
            "final": "blocked" if done.block else "error",
        }[done.status]
        attempts.append(
            Attempt(step, done.engine_id, outcome, time.monotonic() - started, done.reason)
        )
        return done

    def _route_only(
        self, name: str, done: RouteResult | None, url: str, attempts: list[Attempt]
    ) -> ChainResult:
        """A site whose chain is empty: the route did not answer, so nothing does."""
        warnings = list(done.warnings) if done else []
        why = done.reason if done and done.reason else "the route did not run"
        last = attempts[-1] if attempts else None
        if done is None and last and last.step == f"route:{name}" and last.outcome == "error":
            # The route started and raised: say so, not "did not run".
            why = (
                f"the route ran out of time after {last.wall_s:.0f} s"
                if last.reason == "TimeoutError"
                else f"the route failed ({last.reason})"
            )
        warnings.append(f"{name}: {why}; this site is read by its route only")
        blocked = done is not None and (done.status == "blocked" or done.block)
        return ChainResult(
            "blocked" if blocked else "error",
            step=f"route:{name}",
            engine_id=done.engine_id if done else "",
            final_url=url,
            attempts=attempts,
            warnings=warnings,
            no_cache=True,
        )

    def _route_result(
        self, route: Route, done: RouteResult, url: str, attempts: list[Attempt]
    ) -> ChainResult:
        slot = self.engines.get(done.engine_id)
        ok = done.status in ("ok", "partial")
        warnings = list(done.warnings)
        if not ok and done.reason:
            warnings.append(f"{route.name}: {done.reason}")
        return ChainResult(
            done.status
            if done.status in ("ok", "partial")
            else "blocked"
            if done.block
            else "error",
            step=f"route:{route.name}",
            engine_id=done.engine_id,
            engine_version=getattr(slot.engine, "version", "") if slot else "",
            final_url=done.final_url or url,
            content_type=done.content_type if ok else "",
            title=done.title,
            markdown=absolute_links(done.markdown, done.final_url or url) if ok else "",
            attempts=attempts,
            warnings=warnings,
            blocks=list(done.blocks) if ok else [],
            no_cache=done.no_cache,
            cache_variant=done.cache_variant,
            attachment=done.attachment,
            discovered=done.discovered or payloads.Discovery(),
        )

    # ---------------------------------------------------------------- the chain

    async def _chain(
        self,
        url: str,
        timeout_s: float,
        attempts: list[Attempt],
        opts: RequestOpts,
        skip: frozenset[str] = frozenset(),
        blocked: bool = False,
        cookies: Cookies | None = None,
    ) -> ChainResult:
        """The chain itself. skip: steps a route already ran in effect. blocked: a
        route was turned away (the vpn step may run)."""
        mask = self.mask or (logs.CookieMask(cookies) if cookies else None)
        doc_kind = judge.document_url(url)
        chain, site = self.chains.plan(url, document=doc_kind is not None)
        queue = paid_last(chain.steps)
        min_chars = chain.min_chars
        warnings: list[str] = []
        best: _Got | None = None
        partial: _Got | None = None  # HTTP fallback worth another render
        http_shell_seen = False
        shell: _Got | None = None  # a browser rendered, content never came
        recovered_shell: _Got | None = None
        recovered_warnings: tuple[str, ...] = ()
        redirect: _Got | None = None  # only useful if no destination answered
        # A hash route is a script app by definition, like an http shell, whether or not
        # the chain has an http step to skip.
        spa_route = judge.hash_route(url)
        after_block = False  # the short page came after a step was blocked or failed
        doc_bytes: EngineReply | None = None  # a document's bytes, for a DocParser
        discovery_proxy: str | None = None
        deadline = time.monotonic() + timeout_s
        local_docs = "docling" in self.chains.steps["docs"].engines
        blocked_seen = blocked
        challenge_url: str | None = None
        cloudflare_block: _Got | None = None
        declined: str | None = None
        ran: set[str] = set()
        recover_from: _Got | None = None
        recovery_selector = ""
        recovery_field: extraction_mod.FieldName | None = None
        recovery_bytes = budget.MAX_BYTES
        recovery_attempt: Attempt | None = None
        intent = opts.intent or extraction_mod.Intent()

        def finish(
            status: Status, got: _Got | None, step: str = "", *, failure: str = "", **kw: Any
        ) -> ChainResult:
            kw.setdefault("final_url", url)
            if status in {"blocked", "error"}:
                failed = [
                    attempt.label()
                    for attempt in attempts
                    if attempt.outcome in {"blocked", "error", "not_found", "down"}
                ]
                if failure:
                    failed.append(f"{step}: {status} ({failure})")
                if not failed:
                    failed = [attempt.label() for attempt in attempts if attempt.step == step]
                if not failed:
                    failed = [attempt.label() for attempt in attempts]
                if not failed:
                    reason = warnings[-1] if warnings else "no engine could read the page"
                    failed = [f"{step or 'chain'}: {status} ({reason})"]
                warnings[:0] = dict.fromkeys(failed)
            res = ChainResult(status, attempts=attempts, warnings=warnings, step=step, **kw)
            if got is not None:
                slot = self.engines[got.slot_id]
                res.step = got.step
                res.engine_id = got.slot_id
                res.engine_version = getattr(slot.engine, "version", "")
                res.final_url = got.reply.final_url or url
                res.content_type = got.reply.content_type
                res.title, res.markdown, res.blocks = got.title, got.markdown, got.blocks
                res.html = got.reply.html
                res.extraction = got.extraction
                if status in {"ok", "partial"}:
                    res.discovered = got.discovered
                _apply_evidence(res, opts)
            res.cost_class, res.credits = total_cost(attempts)
            return res

        def reject_login(slot: Slot) -> bool:
            if (
                request_cookies(url, cookies)
                and slot.cost not in REMOTE_COSTS
                and self.sessions
                and isinstance(self.resolved, Session)
            ):
                self.sessions.reject(self.resolved)
                return True
            return False

        def finish_recovered(got: _Got) -> ChainResult:
            warnings.extend(note for note in recovered_warnings if note not in warnings)
            warnings.append(f"Incomplete page: {got.step} main-content retry recovered more text")
            return finish("partial", got)

        def limited(step: str, engine_id: str, reason: str) -> ChainResult:
            warnings.append(reason)
            fallback = best or shell or redirect
            if recovered_shell and (
                not fallback or len(recovered_shell.markdown) > len(fallback.markdown)
            ):
                return finish_recovered(recovered_shell)
            if fallback:
                return finish("partial", fallback)
            return finish("error", None, step=step, failure=reason, engine_id=engine_id)

        def end_recovery(reason: str) -> ChainResult:
            assert recover_from is not None
            if recovery_attempt is not None:
                recovery_attempt.reason = reason
            warnings.append(f"Recovery for {recovery_field}: {reason}")
            return finish("partial", recover_from)

        def fetcher_can_render_body() -> bool:
            fetcher = False
            for name in queue:
                if name not in RENDERED_STEPS or name in skip:
                    continue
                step = self.chains.steps[name]
                if self._proxy(step) or (step.when == "blocked_seen" and not blocked_seen):
                    continue
                for eid in self._slots(step, site)[0]:
                    slot = self.engines[eid]
                    if slot.cost == "free":
                        if isinstance(slot.engine, BrowserProvider):
                            return False
                        fetcher |= isinstance(slot.engine, Fetcher)
            return fetcher

        async def probe(
            html: str, final_url: str, observed: tuple[Captured, ...], remaining: float
        ) -> bool:
            assert recover_from is not None
            if final_url != recover_from.reply.final_url:
                return False
            hint = site.files_container if site and site.matches(final_url) else ""
            observed = (
                payloads.public_observations(final_url, list(observed))[:32]
                if not cookies and not opts.session
                else ()
            )
            job = bind(
                extraction_mod.inspect_html,
                html,
                final_url,
                recovery_intent,
                observed,
                files_container=hint,
            )
            report = await asyncio.to_thread(budget.run, job, remaining)
            return (
                report.page.kind != "access_barrier"
                and recovery_field in report.gaps
                and report.fields[recovery_field].state == "missing"
            )

        recovery_intent = intent
        while queue:
            name = queue.pop(0)
            recovering = recover_from is not None
            if recovering and name not in RENDERED_STEPS:
                continue
            if doc_kind and local_docs and name != "docs":
                continue
            ran.add(name)
            step = self.chains.steps[name]
            if name in skip:
                attempts.append(Attempt(name, "", "skipped", reason="the site route asked already"))
                continue
            shape = "document" if name == "paid" and doc_kind else SHAPES[name]
            if name == "http" and spa_route:
                attempts.append(Attempt(name, "", "skipped", reason="a hash route needs a browser"))
                continue
            if (
                name == "stealth"
                and best
                and not blocked_seen
                and not http_shell_seen
                and not partial
                and not shell
            ):
                attempts.append(
                    Attempt(name, "", "skipped", reason="page is short but not blocked")
                )
                continue
            proxy = self._proxy(step)
            if name == "docs" and local_docs:
                # Never replay a proxied discovery directly. For a named
                # document, a docs override takes precedence over HTTP.
                proxy = discovery_proxy or proxy or self._proxy(self.chains.steps["http"])
            if step.when == "blocked_seen" and not blocked_seen:
                attempts.append(Attempt(name, "", "skipped", reason="no step was blocked"))
                continue
            if name == "vpn" and not proxy:
                attempts.append(Attempt(name, "", "skipped", reason="no proxy set"))
                continue
            if name == "paid" and best is not None and best is not partial:
                attempts.append(
                    Attempt(name, "", "skipped", reason="a free step returned the page")
                )
                continue
            if name == "paid" and shell:
                attempts.append(
                    Attempt(name, "", "skipped", reason="a free browser loaded the page")
                )
                continue
            ids, skipped = self._slots(step, site)
            attempts.extend(skipped)
            for eid in ids:
                if eid not in self.engines:
                    attempts.append(Attempt(name, eid, "skipped", reason="engine not loaded"))
                    continue
                slot = self.engines[eid]
                if recovering and (
                    proxy or slot.cost != "free" or not isinstance(slot.engine, BrowserProvider)
                ):
                    continue
                reading = name == "docs" and local_docs
                if reading and slot.cost != "free":
                    attempts.append(Attempt(name, eid, "skipped", reason="local documents only"))
                    continue
                if reading and eid == "docling" and not isinstance(slot.engine, DocParser):
                    return finish("error", None, step=name, failure="document parser unavailable")
                if reading and eid == "docling" and doc_kind == "office":
                    mime = doc_bytes.content_type.lower() if doc_bytes else ""
                    if not (
                        urlsplit(url).path.lower().endswith(".docx") or "wordprocessingml" in mime
                    ):
                        continue
                # The bytes come first, so the guard is asked only about a call that
                # will happen (and a 404 document never reaches the guard).
                if name == "docs" and isinstance(slot.engine, DocParser) and doc_bytes is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return limited(name, eid, "document deadline")
                    try:
                        async with asyncio.timeout(remaining):
                            doc_bytes = await self._bytes(
                                url, deadline, proxy, attempts, opts, cookies
                            )
                    except TimeoutError:
                        return limited(name, eid, "document deadline")
                    if doc_bytes is not None and doc_bytes.cut_document is not None:
                        return limited("http", attempts[-1].engine, attempts[-1].reason)
                    if doc_bytes is not None and doc_bytes.status == "blocked":
                        attempts.append(Attempt(name, eid, "error", reason="no document bytes"))
                        return finish("blocked", None, step="http")
                    if doc_bytes is not None and doc_bytes.status == "too_large":
                        return limited("http", attempts[-1].engine, attempts[-1].reason)
                    if doc_bytes is not None and doc_bytes.status == "not_found":
                        # A 404 or 410 is an answer: no parser and no paid step (R1).
                        gone = attempts[-1].engine
                        return finish(
                            "error",
                            None,
                            step="http",
                            engine_id=gone,
                            engine_version=getattr(self.engines[gone].engine, "version", ""),
                            final_url=doc_bytes.final_url or url,
                        )
                    if doc_bytes is None:
                        attempts.append(Attempt(name, eid, "error", reason="no document bytes"))
                        if reading:
                            return finish("error", None, step="http")
                        continue
                if reading and doc_bytes is not None:
                    destination = self.chains.site_for(doc_bytes.final_url)
                    if destination and destination.chain == ():
                        return finish(
                            "error",
                            None,
                            step="http",
                            failure="redirect requires a site route",
                            no_cache=True,
                        )
                    if not doc_bytes.raw or doc_bytes.http_status not in (None, 200):
                        return finish(
                            "error", None, step="http", failure="no complete document bytes"
                        )
                    if eid == "docling" and not doc_bytes.raw.lstrip().startswith(
                        (b"%PDF-", b"PK\x03\x04")
                    ):
                        return finish(
                            "error", None, step="http", failure="invalid document signature"
                        )
                # A URL reader cannot replay a private byte fetch.
                if (
                    reading
                    and not isinstance(slot.engine, DocParser)
                    and (cookies or proxy or opts.session)
                ):
                    return finish(
                        "error", None, step=name, failure="URL reader cannot replay a private fetch"
                    )
                guarded: GuardRequest | None = None
                if name == "paid" or slot.cost in PAID_COSTS:
                    if partial and partial.verdict.free_only:
                        reason = (
                            "inline script alone"
                            if partial.verdict.inline_only
                            else "readable page with widget"
                        )
                        attempts.append(Attempt(name, eid, "skipped", reason=reason))
                        continue
                    guarded = GuardRequest(url, name, eid, slot.cost, opts=opts)
                    decision = await self.guard.allow(guarded)
                    if not decision.allowed:
                        attempts.append(Attempt(name, eid, "skipped", reason=decision.reason))
                        declined = decision.reason
                        continue
                started = time.monotonic()
                attempt = Attempt(name, eid, "error")
                attempts.append(attempt)
                if recovering:
                    recovery_attempt = attempt
                if guarded is not None:
                    attempt.cost_class = "metered" if slot.cost == "metered" else "paid"
                credits: float | None = None
                try:
                    # Only a document read spends the common deadline. Before a
                    # reply, an extensionless URL is an ordinary page: its HTTP or
                    # VPN step, pacing included, keeps the step timeout. Time it
                    # spent still counts once the reply turns out a document.
                    bounded = reading or recovering
                    remaining = deadline - started if bounded else timeout_s
                    if bounded and remaining <= 0:
                        raise TimeoutError
                    async with asyncio.timeout(remaining if bounded else None):
                        reply = await self._call(
                            step,
                            slot,
                            url,
                            remaining,
                            proxy,
                            doc_bytes,
                            opts,
                            cookies,
                            deadline=deadline if bounded else None,
                            recovery_selector=recovery_selector,
                            recovery_bytes=recovery_bytes,
                            recovery_probe=probe if recovering and opts.wait is None else None,
                            wait_for_redirect=not recovering
                            and not blocked_seen
                            and (http_shell_seen or shell is not None or redirect is not None),
                        )
                    credits = reply.credits
                except asyncio.CancelledError:
                    attempt.wall_s = time.monotonic() - started
                    attempt.reason = "cancelled"
                    raise
                except Exception as exc:  # noqa: BLE001 - one engine's bug is that engine's failure
                    attempt.wall_s = time.monotonic() - started
                    if reading and isinstance(exc, PermissionError):
                        attempt.reason = "document refused"
                        return finish("blocked", None, step=name)
                    if reading and isinstance(exc, TimeoutError):
                        attempt.reason = "document deadline"
                        return limited(name, eid, attempt.reason)
                    if recovering:
                        return end_recovery(
                            "deadline reached"
                            if isinstance(exc, TimeoutError)
                            else "browser unavailable"
                        )
                    attempt.reason = type(exc).__name__
                    warnings.append(f"{eid}: {type(exc).__name__}")
                    blocked_seen = True
                    continue
                finally:
                    # Exactly one spent() per allowed call: None when the call raised.
                    if guarded is not None:
                        charged = await self.guard.spent(guarded, credits)
                        amount = charged if charged is not None else credits
                        if type(amount) in (int, float) and math.isfinite(amount):
                            attempt.credits = max(0.0, amount)
                wall = reply.wall_s or (time.monotonic() - started)
                attempt.wall_s = wall
                destination_url = reply.redirect_to or reply.final_url
                if (
                    reply.http_status not in judge.FINAL_STATUSES
                    and destination_url
                    and extraction_mod.login_redirect(url, destination_url)
                ):
                    report = extraction_mod.access_barrier(
                        "login required", "HTTP authentication redirect"
                    )
                    attempt.outcome, attempt.reason = "blocked", "login required"
                    if reply.http_status is not None:
                        attempt.reason += f" (HTTP {reply.http_status})"
                    warnings.append("login required")
                    evidence = replace(
                        reply,
                        final_url=extraction_mod.login_location(url, destination_url),
                        html="",
                        captured=[],
                        redirect_to="",
                    )
                    got = _Got(
                        name,
                        eid,
                        evidence,
                        "",
                        "",
                        judge.Verdict("challenge", attempt.reason),
                        [],
                        report,
                        payloads.Discovery(),
                    )
                    return finish(
                        "blocked",
                        got,
                        no_cache=not reply.cloudflare_challenge and reject_login(slot),
                    )
                if not reading and reply.cut_document is not None:
                    # A successful final response named a document, then its transfer
                    # ran out. Never read the cut bytes, fetch again or ask the guard:
                    # the document is identified, and its time counts from the chain's
                    # start.
                    late = time.monotonic() >= deadline
                    attempt.reason = "document deadline" if late else "document timeout"
                    return limited(name, eid, attempt.reason)
                if reading and reply.http_status in (401, 403, 429):
                    attempt.outcome = "blocked"
                    attempt.reason = f"HTTP {reply.http_status}"
                    return finish("blocked", None, step=name)
                if reply.final_url and reply.final_url != url:
                    destination = self.chains.site_for(reply.final_url)
                    if destination and destination.chain == ():
                        reason = "redirected to a page that requires its site route"
                        attempt.reason = reason
                        warnings.append(reason)
                        return finish("error", None, step=name, no_cache=True)
                # A single conversion cannot establish readiness of both pipelines.
                if (
                    eid != "docling"
                    and self.health.get(eid, {}).get("ok") is False
                    and reply.status in ("ok", "not_found")
                ):
                    self.health[eid] = {"ok": True, "detail": "answered a fetch", "at": time.time()}
                if _oversized(reply):
                    reason = "response size limit"
                    attempt.reason = reason
                    if recovering:
                        return end_recovery(reason)
                    return limited(name, eid, reason)
                capture_bytes = len((reply.html or reply.markdown).encode()) + sum(
                    len(capture.body) for capture in reply.captured
                )
                kind = None if shape == "document" else judge.reply_kind(reply)
                t = replace(self.thresholds, min_chars=min_chars)
                report = None
                discovery = payloads.Discovery()
                retry = None
                try:
                    if kind or (reply.status != "ok" and not reply.html):
                        title, md, blocks = "", "", []
                        verdict = judge.judge(reply, "", "", shape, t)
                    else:
                        observed = (
                            payloads.public_observations(reply.final_url, reply.captured)
                            if not cookies and not opts.session and not proxy
                            else ()
                        )
                        reply = await asyncio.to_thread(_conversion_page, reply, mask)
                        reply.captured = list(observed[:32])
                        reply.capture_limited |= len(observed) > 32
                        read = bind(
                            _read_page,
                            main=self.main,
                            converter=self.converter,
                            shape=shape,
                            thresholds=t,
                            keep_duplicates=opts.keep_duplicates,
                            intent=recovery_intent if recovering else intent,
                            discover_payloads=not cookies and not opts.session and not proxy,
                            site=site,
                        )
                        seconds = (
                            deadline - time.monotonic() if reading or recovering else timeout_s
                        )
                        if (reading or recovering) and seconds <= 0:
                            raise budget.LimitExceeded
                        page = await asyncio.to_thread(budget.run, bind(read, reply), seconds)
                        title, md, blocks, notes, verdict, report, discovery, retry = page
                        if (
                            name == "http"
                            and verdict.kind in ("shell", "thin")
                            and opts.intent is None
                            and slot.cost == "free"
                            and not (cookies or opts.session or proxy)
                            and reply.http_status == 200
                            and _is_html(reply.content_type)
                            and (
                                alternate := convert_mod.markdown_alternate(
                                    reply.html, reply.final_url or url
                                )
                            )
                        ):
                            picked = await self._read_markdown(slot, alternate, timeout_s, read)
                            attempt.wall_s = time.monotonic() - started
                            if picked:
                                reply, page = picked
                                # Keep the title supplied by the HTML document.
                                _, md, blocks, notes, verdict, report, discovery, retry = page
                        warnings.extend(notes)
                except budget.LimitExceeded:
                    reason = "conversion resource limit"
                    attempt.reason = reason
                    if recovering:
                        return end_recovery(
                            "deadline reached" if time.monotonic() >= deadline else reason
                        )
                    return limited(name, eid, reason)
                except Exception as exc:
                    # A main-content bug is the core's failure, not this engine's: it
                    # still aborts the call, but the row keeps the step that fetched.
                    if isinstance(exc, _ConversionError):
                        logging.getLogger(__name__).error("conversion failed in %s", exc)
                    attempt.reason = f"main content: {type(exc).__name__}"
                    raise
                got = _Got(
                    name,
                    eid,
                    replace(reply, captured=[]),
                    title,
                    md,
                    verdict,
                    blocks,
                    report,
                    discovery,
                )
                attempt.outcome, attempt.reason = verdict.outcome, verdict.reason
                if (
                    verdict.kind == "challenge"
                    and reply.http_status is not None
                    and verdict.reason != f"HTTP {reply.http_status}"
                ):
                    attempt.reason = f"{verdict.reason} (HTTP {reply.http_status})"
                if report and report.page.kind == "access_barrier" and verdict.kind == "challenge":
                    blocked_page = replace(got, reply=replace(got.reply, html=""))
                    if (
                        verdict.reason != extraction_mod.CLOUDFLARE_CHALLENGE_REASON
                        or opts.stop_on_block
                        or reading
                        or recovering
                    ):
                        warnings.append(verdict.reason)
                        rejected = (
                            verdict.reason == "login required"
                            and not reply.cloudflare_challenge
                            and reject_login(slot)
                        )
                        return finish("blocked", blocked_page, no_cache=rejected)
                    cloudflare_block = blocked_page
                if (opts.stop_on_block or reading) and verdict.kind == "challenge":
                    return finish("blocked", None, final_url=reply.final_url or url)
                if recovering:
                    assert recover_from and recover_from.extraction
                    attempt.reason = f"recovery for {recovery_field}"
                    if verdict.kind == "challenge":
                        warnings.append(verdict.reason)
                        return finish("blocked", None, step=name, engine_id=eid)
                    original = recover_from.extraction
                    if reply.recovery_note:
                        return end_recovery(reply.recovery_note)
                    if time.monotonic() >= deadline:
                        return end_recovery("deadline reached")
                    if capture_bytes > recovery_bytes:
                        return end_recovery("response size limit")
                    if reply.final_url != recover_from.reply.final_url:
                        return end_recovery("page changed")
                    if not report or verdict.kind in {"document", "binary", "not_found", "failed"}:
                        return end_recovery("evidence unavailable")
                    if recovery_field not in report.fields:
                        return end_recovery("no progress")
                    if report.fields[recovery_field].state == "unavailable":
                        return end_recovery("evidence unavailable")
                    if (
                        report.fields[recovery_field].state != "present"
                        or (original.item and original.item != report.item)
                        or (original.page.kind not in {"unknown", report.page.kind})
                        or any(
                            evidence.state == "present"
                            and (
                                field not in report.fields
                                or report.fields[field].state != "present"
                                or type(evidence.value) is not type(report.fields[field].value)
                                or evidence.value != report.fields[field].value
                            )
                            for field, evidence in original.fields.items()
                        )
                        or not set(original.required).issubset(report.required)
                    ):
                        return end_recovery("no progress")
                    reason = "attempt limit" if report.gaps else "resolved"
                    warnings.append(f"Recovery for {recovery_field}: {reason}")
                    attempt.outcome = "partial" if report.gaps else "ok"
                    return finish(attempt.outcome, got)
                thin_can_render = verdict.kind == "thin" and any(
                    step_name in RENDERED_STEPS
                    and step_name not in skip
                    and any(
                        engine in self.engines
                        for engine in self._slots(self.chains.steps[step_name], site)[0]
                    )
                    for step_name in queue
                )
                if (
                    report
                    and report.gaps
                    and verdict.kind in {"ok", "shell", "thin"}
                    and (opts.intent is not None or report.page.kind != "unknown" or report.ready)
                ):
                    if any(report.fields[field].state == "unavailable" for field in report.gaps):
                        warnings.append("Recovery stopped: required evidence unavailable")
                        return finish("partial", got)
                    ready = report.ready
                    if (
                        ready
                        and ready[0] in report.gaps
                        and report.fields[ready[0]].state == "missing"
                        and shape == "http"
                        and name == "http"
                        and not proxy
                        and reply.final_url == url
                        and not blocked_seen
                        and any(s in RENDERED_STEPS for s in queue)
                    ):
                        if ready[0] == "body" and fetcher_can_render_body():
                            # Keep ordinary rendering available for a loading shell.
                            http_shell_seen = True
                        else:
                            recover_from = got
                            recovery_field, recovery_selector = ready
                            recovery_intent = replace(intent, required=report.required)
                            recovery_bytes -= capture_bytes
                            if recovery_bytes <= 0:
                                return end_recovery("response size limit")
                            if time.monotonic() >= deadline:
                                return end_recovery("deadline reached")
                            break
                    if verdict.kind == "ok" or (verdict.kind == "thin" and not thin_can_render):
                        warnings.append(NO_RECOVERY)
                        return finish("partial", got)
                if verdict.kind == "ok" or (
                    verdict.kind == "thin"
                    and report
                    and report.required
                    and not report.gaps
                    and (shape == "rendered" or not thin_can_render)
                ):
                    if verdict.kind == "thin":
                        warnings.append("short page: no step returned more than this")
                    return finish("ok", got)
                if verdict.kind == "not_found":
                    # A real "not found" is an answer, not a bot wall: stop here.
                    warnings.append(f"Page not found ({verdict.reason})")
                    return finish(
                        "error",
                        None,
                        step=name,
                        engine_id=eid,
                        engine_version=getattr(slot.engine, "version", ""),
                        final_url=reply.final_url or url,
                    )
                if verdict.kind == "binary":
                    warnings.append(verdict.reason)
                    return finish(
                        "error",
                        None,
                        step=name,
                        engine_id=eid,
                        engine_version=getattr(slot.engine, "version", ""),
                        final_url=reply.final_url or url,
                    )
                if verdict.kind == "document":
                    # B1: never read a document as text. The documents chain takes over.
                    doc_kind = verdict.document
                    if local_docs and reply.raw is None:
                        return finish(
                            "error", None, step=name, failure="no document bytes", engine_id=eid
                        )
                    discovery_proxy = proxy
                    doc_bytes = reply if reply.raw is not None else None
                    min_chars = self.chains.chains["documents"].min_chars
                    docs_chain = self.chains.plan(url, document=True)[0].steps
                    queue = paid_last([s for s in docs_chain if s not in ran])
                    break
                # Stop this step before any backup engine. A readable paragraph
                # beside a widget or large script can still get a free render.
                if verdict.kind == "shell" or verdict.free_only:
                    if verdict.redirect:
                        redirect = got
                    elif shape == "http":
                        http_shell_seen |= verdict.kind == "shell"
                        if partial is None or len(md) > len(partial.markdown):
                            partial = got
                        if best is None or len(md) > len(best.markdown):
                            best = got
                            after_block = blocked_seen
                    elif shell is None or len(md) > len(shell.markdown):
                        shell = got
                    # Keep a useful retry available without changing the shell verdict
                    # or stopping the next browser step.
                    if retry and (
                        recovered_shell is None
                        or len(retry.markdown) >= len(recovered_shell.markdown)
                    ):
                        recovered_shell = replace(
                            got,
                            title=retry.title,
                            markdown=retry.markdown,
                            blocks=blocks
                            + [block for block in retry.blocks if block not in blocks],
                        )
                        recovered_warnings = retry.warnings
                    break
                if verdict.kind in ("challenge", "failed"):
                    blocked_seen = True
                    if verdict.kind == "challenge" and challenge_url is None:
                        challenge_url = reply.final_url or url
                    continue
                # thin: a short page is a fallback, worth more than a loading skeleton.
                # A render at least as long as the http shell replaces it too: the
                # browser has loaded the page, so the paid step is not asked.
                if md.strip() and (
                    best is None
                    or len(md) > len(best.markdown)
                    or (
                        best is partial
                        and (
                            judge.loading_shell(best.markdown)
                            or (shape == "rendered" and len(md) >= len(best.markdown))
                        )
                    )
                ):
                    best = got
                    after_block = blocked_seen

        if recover_from is not None:
            return end_recovery("no eligible free local browser")
        if best is None and shell is None and redirect is not None:
            partial = best = redirect
        if best is not None and best is partial and shell is not None:
            if len(shell.markdown) > len(best.markdown):
                best, partial = None, None
        fallback = best or shell
        if recovered_shell and (
            not fallback or len(recovered_shell.markdown) > len(fallback.markdown)
        ):
            return finish_recovered(recovered_shell)
        if best is None and shell is not None:
            warnings.append(
                f"Incomplete page: {shell.verdict.reason}; "
                "the page did not finish loading in any browser step"
            )
            return finish("partial", shell)
        if best is not None:
            if reason := best.verdict.incomplete_render:
                warnings.append(f"Incomplete page: {reason} in the rendered page")
                return finish("partial", best)
            if best is partial and best.verdict.kind == "shell":
                note = f"; paid step not allowed: {declined}" if declined else ""
                # Name only the rendering steps this chain has engines for (D2).
                renderers = [
                    s
                    for s in chain.steps
                    if s in RENDERED_STEPS and self._slots(self.chains.steps[s], site)[0]
                ]
                why = (
                    f"{', '.join(renderers)} did not render more"
                    if renderers
                    else "this chain has no step that renders pages"
                )
                result = finish("partial", best)
                result.warnings.append(f"Incomplete page: {best.verdict.reason}; {why}{note}")
                return result
            # A short page is the page (example.com): ok, with a warning that no step
            # returned more. After a shell verdict, or on a hash route, it may be a
            # render that came too early; after a block it may be a block page the
            # challenge markers miss. Those stay partial.
            warnings.append("short page: no step returned more than this")
            whole = (
                not http_shell_seen
                and shell is None
                and not spa_route
                and not judge.hash_route(best.reply.final_url)
                and not after_block
            )
            return finish("ok" if whole else "partial", best)
        if declined:
            warnings.append(f"paid step not allowed: {declined}")
        if doc_kind:
            warnings.append(f"document ({doc_kind}): no document reader read it")
        if cloudflare_block is not None:
            warnings.append(cloudflare_block.verdict.reason)
            return finish("blocked", cloudflare_block)
        return finish(
            "blocked" if challenge_url or declined else "error",
            None,
            final_url=challenge_url or url,
        )


def http_only(engine_ids: list[str], min_chars: int = judge.DEFAULT_MIN_CHARS) -> Chains:
    """A chain with only the http step, played by these engines in order. For tests
    and for a core started without chains.toml (never the deployed core)."""
    steps = {name: Step(name, ()) for name in STEP_NAMES}
    steps["http"] = Step("http", tuple(engine_ids))
    return Chains(
        steps=steps,
        chains={
            "default": Chain("default", ("http",), min_chars),
            "documents": Chain("documents", ("docs", "paid"), 0),
        },
    )
