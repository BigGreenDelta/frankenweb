"""engines.toml plus engines.local.toml, merged in memory only.

The repo side holds the CI-tested defaults; his side changes them table by
table: a key in the local file replaces the same key, a new table adds an
engine. The merged config is never written to disk; `fw engines config --show`
prints it.
"""

import copy
import hashlib
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .kinds import cargo
from .paths import Paths

SCHEMA = 1
SECTIONS = ("engines", "browsers")
KINDS = {
    "pypi",
    "git",
    "npm",
    "cargo",
    "github-release",
    "oci",
    "wasm",
    "playwright",
    "patchright",
    "camoufox",
    "hf",
    "remote",
}
# Kinds this version can lock and sync. The others may be declared but must
# stay disabled until their stage lands.
SUPPORTED = {"pypi", "github-release", "remote", "playwright", "patchright"}
UPDATE_RULES = {"strict", "patch", "minor"}
RUN_MODES = {"inproc", "worker", "server", "service", "remote", "wasm"}
COSTS = {"free", "free-remote", "metered", "paid"}
# How much a call may cost, lowest first. A local file may raise an engine's cost,
# never lower it: otherwise it could take a paid engine past the spending guard.
COST_RANK = {"free": 0, "free-remote": 1, "metered": 2, "paid": 3}
# SPDX ids that may run in-process (imported into the core or a worker).
INPROC_LICENCES = ("MIT", "BSD", "Apache-2.0", "ISC", "MPL-2.0", "PSF", "Unlicense", "LGPL")
INPROC_EXACT_LICENCES = {"0BSD", "Zlib", "CC0-1.0", "CNRI-Python", "BSL-1.0", "HPND"}
BOUNDARY_ONLY = ("AGPL", "GPL", "SSPL")

TOP_KEYS = {"schema", "defaults", *SECTIONS}
DEFAULT_KEYS = {"env_allow", "platforms", "update", "cost", "timeout_s"}
COMMON_KEYS = {
    "kind",
    "enabled",
    "group",
    "entry",
    "licence",
    "cost",
    "update",
    "run",
    "caps",
    "health",
    "env_allow",
    "platforms",
    "sessions",
    "notes",
}
KIND_KEYS = {
    "pypi": {"package", "version", "exclude"},
    "github-release": {"repo", "tag", "asset"},
    "remote": {"base_url"},
    "playwright": {"follows", "install"},
    "patchright": {"follows", "install"},
}
# Browser kinds: the Python package whose version fixes the browser revision, and
# the install arguments its CLI accepts here (no --with-deps: that runs apt as root;
# no --force).
BROWSER_PACKAGES = {"playwright": "playwright", "patchright": "patchright"}
BROWSER_INSTALL_ARGS = {
    "chromium",
    "chromium-headless-shell",
    "ffmpeg",
    "--only-shell",
    "--no-shell",
}
# Kinds declared for later stages (always disabled for now) may carry their source keys.
LATER_KEYS = {
    "package",
    "version",
    "repo",
    "tag",
    "asset",
    "url",
    "commit",
    "image",
    "digest",
    "model",
    "revision",
    "path",
    "base_url",
    "args",
    "env",
}
RUN_KEYS = {"mode", "protocol", "port", "args", "env", "ready_file", "health"}
EXACT_VERSION = re.compile(r"==\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?")
MOVING_TAGS = {"latest", "main", "master", "head", "nightly", "stable", "dev", "edge", "trunk"}
TYPES: dict[str, type | tuple[type, ...]] = {
    "kind": str,
    "enabled": bool,
    "group": str,
    "entry": str,
    "licence": str,
    "cost": str,
    "update": str,
    "run": dict,
    "caps": list,
    "health": dict,
    "package": str,
    "version": str,
    "repo": str,
    "tag": str,
    "asset": (str, dict),
    "base_url": str,
    "follows": str,
    "install": list,
    "exclude": list,
}
# A package name as uv takes it in exclude-dependencies (PEP 508 name, no extras).
PACKAGE_NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")


class ConfigError(ValueError):
    pass


def _load(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name}: {exc}") from None


def merge(base: dict[str, Any], local: dict[str, Any]) -> dict[str, Any]:
    """Apply the local file to the defaults, table by table."""
    out = copy.deepcopy(base)
    for top, value in local.items():
        if top == "schema":
            continue
        if top in SECTIONS or top == "defaults":
            if not isinstance(value, dict):
                raise ConfigError(f"[{top}] must be a table")
            target = out.setdefault(top, {})
            if top == "defaults":
                target.update(value)
                continue
            for name, table in value.items():
                if not isinstance(table, dict):
                    raise ConfigError(f"[{top}.{name}] must be a table")
                target.setdefault(name, {}).update(table)
        else:
            raise ConfigError(
                f"unknown top-level key {top!r} in engines.local.toml "
                f"(allowed: {', '.join(sorted(TOP_KEYS))})"
            )
    return out


def config_sha256(merged: dict[str, Any]) -> str:
    blob = json.dumps(merged, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


@dataclass(frozen=True)
class EngineSpec:
    id: str
    section: str  # engines or browsers
    table: dict[str, Any]
    defaults: dict[str, Any]

    def get(self, key: str, default: Any = None) -> Any:
        if key in self.table:
            return self.table[key]
        return self.defaults.get(key, default)

    @property
    def kind(self) -> str:
        return self.table["kind"]

    @property
    def enabled(self) -> bool:
        return bool(self.table.get("enabled", True))

    @property
    def group(self) -> str:
        return self.table.get("group", self.id)

    @property
    def update(self) -> str:
        return self.get("update", "patch")

    @property
    def in_core(self) -> bool:
        """Installed into the core venv: in-process whatever run.mode says."""
        return self.kind == "pypi" and self.group == "core"

    @property
    def run_mode(self) -> str:
        run = self.table.get("run") or {}
        if run.get("mode"):
            return run["mode"]
        if self.kind == "pypi":
            return "inproc" if self.group == "core" else "worker"
        if self.kind == "remote":
            return "remote"
        return "server"


@dataclass(frozen=True)
class Config:
    merged: dict[str, Any]
    has_local: bool

    @property
    def sha256(self) -> str:
        return config_sha256(self.merged)

    @property
    def defaults(self) -> dict[str, Any]:
        return self.merged.get("defaults", {})

    def specs(self) -> list[EngineSpec]:
        out = []
        for section in SECTIONS:
            for name, table in sorted(self.merged.get(section, {}).items()):
                out.append(EngineSpec(name, section, table, self.defaults))
        return out

    def enabled(self) -> list[EngineSpec]:
        return [s for s in self.specs() if s.enabled]

    def spec(self, engine_id: str) -> EngineSpec:
        for s in self.specs():
            if s.id == engine_id:
                return s
        raise KeyError(engine_id)


def load(paths: Paths, use_local: bool = True) -> Config:
    base_file = paths.defaults / "engines.toml"
    if not base_file.is_file():
        raise ConfigError(f"no engines.toml in {paths.defaults}")
    base = _load(base_file)
    local_file = paths.local / "engines.local.toml"
    has_local = use_local and local_file.is_file()
    merged = merge(base, _load(local_file)) if has_local else base
    cfg = Config(merged, has_local)
    validate(cfg)
    if has_local and (problems := cost_lowered(base, merged)):
        raise ConfigError("; ".join(problems))
    return cfg


def effective_cost(doc: dict[str, Any], name: str) -> str | None:
    """The cost the core gives engine id name, whatever table kind defines it: its own
    cost, else [defaults] cost, else paid (the core's rule for an engine with no
    cost). None when no table has that id."""
    for section in SECTIONS:
        if name in doc.get(section, {}):
            table = doc[section][name]
            return str(table.get("cost", doc.get("defaults", {}).get("cost", "paid")))
    return None


def cost_lowered(base: dict[str, Any], merged: dict[str, Any]) -> list[str]:
    """Ids of the repo file whose cost the local file lowers (paid to free, ...), in
    any table kind ([engines], [browsers]) and through [defaults] cost too.

    An engine only the local file defines keeps the cost it declares."""
    problems = []
    for name in sorted({n for section in SECTIONS for n in base.get(section, {})}):
        was, now = effective_cost(base, name), effective_cost(merged, name)
        if was in COST_RANK and COST_RANK.get(now or "", -1) < COST_RANK[was]:
            problems.append(
                f"{name}: engines.local.toml may not lower cost from {was!r} to {now!r}"
            )
    return problems


def spdx_terms(expr: str) -> tuple[str, list[str]]:
    """Split an SPDX expression: ("or", terms) when it is a plain OR list, else ("and", terms).

    Anything with AND, WITH or parentheses is read conservatively as "and": every
    term must pass. The exception after WITH is not a term: an exception only grants
    extra permissions, so the licence before it decides."""
    tokens = re.findall(r"\(|\)|[^\s()]+", expr)
    ops = {t.upper() for t in tokens if t.upper() in {"AND", "OR", "WITH"}}
    after_with = {i + 1 for i, t in enumerate(tokens) if t.upper() == "WITH"}
    terms = [
        t
        for i, t in enumerate(tokens)
        if t.upper() not in {"AND", "OR", "WITH", "(", ")"} and i not in after_with
    ]
    if ops == {"OR"} and "(" not in tokens:
        return "or", terms
    return "and", terms


def _term_inproc_ok(term: str) -> bool:
    t = term.upper()
    if t.startswith("LGPL"):
        return True
    if t.startswith(BOUNDARY_ONLY):
        return False
    return term in INPROC_EXACT_LICENCES or term.startswith(INPROC_LICENCES)


def inproc_ok(lic: str) -> bool:
    """May code under this licence share a process (or a venv) with other engines?"""
    op, terms = spdx_terms(lic)
    ok = [_term_inproc_ok(t) for t in terms]
    return bool(terms) and (any(ok) if op == "or" else all(ok))


BOUNDARY_MODES = {"server", "service"}


def licence_problem(spec: EngineSpec) -> str | None:
    """The licence gate: copyleft engines only across a process or network boundary."""
    lic = str(spec.get("licence", ""))
    if not lic:
        return f"{spec.id}: no licence recorded"
    mode = "inproc" if spec.in_core else spec.run_mode
    if mode not in {"inproc", "worker", "wasm"}:
        return None
    if inproc_ok(lic):
        return None
    op, terms = spdx_terms(lic)
    if any(t.upper().startswith(BOUNDARY_ONLY) and not t.upper().startswith("LGPL") for t in terms):
        return f"{spec.id}: {lic} may only run as server, service or remote, not {mode}"
    return f"{spec.id}: licence {lic} is not on the in-process allowlist"


def shared_group_problems(cfg: Config) -> list[str]:
    """A pypi group is one venv. When it holds an engine that must stay across a process
    boundary (copyleft), every engine in it must be a server or service: a worker or
    in-process engine would run with the copyleft package installed beside it. Disabled
    engines count, because the group's lock installs them too, and so do pypi entries of
    every section (browsers included)."""
    by_group: dict[str, list[EngineSpec]] = {}
    for s in cfg.specs():
        if s.kind == "pypi":
            by_group.setdefault(s.group, []).append(s)
    problems = []
    for group, specs in sorted(by_group.items()):
        bound = [s.id for s in specs if s.get("licence") and not inproc_ok(str(s.get("licence")))]
        near = [s.id for s in specs if s.in_core or s.run_mode not in BOUNDARY_MODES]
        if bound and near and len(specs) > 1:
            problems.append(
                f"group {group}: {', '.join(bound)} must stay across a process boundary but"
                f" shares a venv with {', '.join(i for i in near if i not in bound) or 'it'};"
                " give it a group of its own"
            )
    return problems


def _shape_problems(cfg: Config) -> list[str]:
    """Keys and value types, checked before any property reads them."""
    problems: list[str] = []
    merged = cfg.merged
    for top in merged:
        if top not in TOP_KEYS:
            problems.append(f"unknown top-level key {top!r}")
    defaults = merged.get("defaults", {})
    if not isinstance(defaults, dict):
        return [*problems, "[defaults] must be a table"]
    for k in defaults:
        if k not in DEFAULT_KEYS:
            problems.append(f"[defaults]: unknown key {k!r}")
    for section in SECTIONS:
        tables = merged.get(section, {})
        if not isinstance(tables, dict):
            problems.append(f"[{section}] must be a table")
            continue
        for name, table in tables.items():
            if not isinstance(table, dict):
                problems.append(f"[{section}.{name}] must be a table")
                continue
            kind = table.get("kind")
            allowed = COMMON_KEYS | KIND_KEYS.get(kind, LATER_KEYS if kind in KINDS else set())
            for k, v in table.items():
                if k not in allowed:
                    problems.append(f"{name}: unknown key {k!r}")
                elif k in TYPES and not isinstance(v, TYPES[k]):
                    problems.append(f"{name}: {k} must be a {_type_name(TYPES[k])}")
            run = table.get("run")
            if isinstance(run, dict):
                for k in run:
                    if k not in RUN_KEYS:
                        problems.append(f"{name}: unknown key run.{k!r}")
                if "mode" in run and not isinstance(run["mode"], str):
                    problems.append(f"{name}: run.mode must be a string")
            caps = table.get("caps")
            if isinstance(caps, list) and not all(isinstance(c, str) for c in caps):
                problems.append(f"{name}: caps must be a list of strings")
    if not isinstance(defaults.get("update", ""), str):
        problems.append("[defaults]: update must be a string")
    return problems


def _type_name(t: type | tuple[type, ...]) -> str:
    names: dict[type, str] = {bool: "true or false", str: "string", dict: "table", list: "list"}
    ts = t if isinstance(t, tuple) else (t,)
    return " or ".join(names.get(x, x.__name__) for x in ts)


def _browser_problems(s: EngineSpec) -> list[str]:
    problems = []
    if s.section != "browsers":
        problems.append(f"{s.id}: kind {s.kind} belongs in [browsers]")
    want = BROWSER_PACKAGES[s.kind]
    if s.table.get("follows") != want:
        problems.append(f"{s.id}: follows must be {want!r} (its version fixes the revision)")
    install = s.table.get("install")
    if not install or not all(isinstance(a, str) for a in install):
        problems.append(f"{s.id}: install must be a non-empty list of strings")
    else:
        bad = [a for a in install if a not in BROWSER_INSTALL_ARGS]
        if bad:
            problems.append(
                f"{s.id}: install may hold only {sorted(BROWSER_INSTALL_ARGS)}, not {bad}"
            )
        if not any(not a.startswith("-") for a in install):
            problems.append(f"{s.id}: install names no browser")
    if s.update != "strict":
        problems.append(f'{s.id}: browsers move only with the owner (update = "strict")')
    if (s.table.get("run") or {}).get("mode"):
        problems.append(
            f"{s.id}: browsers have no run mode; the engines that need them launch them"
        )
    return problems


def _exclude_problems(s: EngineSpec) -> list[str]:
    """`exclude`: packages left out of the engine's group venv (uv exclude-dependencies),
    for a dependency the engine works without. Strict: a list of plain package names,
    never the engine's own package, never in the core group (its venv is the core's)."""
    names = s.table["exclude"]
    if not names or not all(isinstance(n, str) and PACKAGE_NAME.fullmatch(n) for n in names):
        return [f"{s.id}: exclude must be a non-empty list of package names"]
    own = re.sub(r"[-_.]+", "-", str(s.table.get("package", ""))).lower()
    if own in {re.sub(r"[-_.]+", "-", n).lower() for n in names}:
        return [f"{s.id}: exclude cannot name the engine's own package"]
    if s.in_core:
        return [f"{s.id}: exclude needs a group of its own (the core group is the core's venv)"]
    return []


def validate(cfg: Config) -> None:
    problems = _shape_problems(cfg)
    if problems:
        raise ConfigError("; ".join(problems))
    if cfg.merged.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")
    # One id names one engine: the store, the locks and the core key engines by id,
    # so a second table with the same id would shadow the first (its cost too).
    seen: dict[str, str] = {}
    for s in cfg.specs():
        if s.id in seen:
            problems.append(
                f"{s.id}: defined in [{seen[s.id]}] and [{s.section}]; ids must be unique"
            )
        seen.setdefault(s.id, s.section)
    for s in cfg.specs():
        kind = s.table.get("kind")
        if kind not in KINDS:
            problems.append(f"{s.id}: unknown kind {kind!r}")
            continue
        if s.update not in UPDATE_RULES:
            problems.append(f"{s.id}: update must be one of {sorted(UPDATE_RULES)}")
        if s.run_mode not in RUN_MODES:
            problems.append(f"{s.id}: unknown run mode {s.run_mode!r}")
        if s.section == "engines" and s.get("cost") not in COSTS:
            problems.append(f"{s.id}: cost must be one of {sorted(COSTS)}")
        if s.id == cargo.NAME:
            if s.section != "engines" or not cargo.supported(s.table):
                problems.append(f"{s.id}: expected the pinned free server and empty env_allow")
        elif s.enabled and kind not in SUPPORTED:
            problems.append(f"{s.id}: kind {kind} is not supported yet; set enabled = false")
        if kind == "pypi" and not (s.table.get("package") and s.table.get("version")):
            problems.append(f"{s.id}: pypi needs package and version")
        elif kind == "pypi" and not EXACT_VERSION.fullmatch(s.table["version"]):
            problems.append(
                f"{s.id}: version must be one exact pin (==X.Y.Z), not {s.table['version']!r}"
            )
        if "exclude" in s.table:
            problems += _exclude_problems(s)
        if s.in_core and (s.table.get("run") or {}).get("mode", "inproc") != "inproc":
            problems.append(f"{s.id}: engines in the core group run in-process; drop run.mode")
        tag = s.table.get("tag")
        if (
            kind == "github-release"
            and tag
            and (MOVING_TAGS & set(re.split(r"[-_./+]", tag.lower())) or not re.search(r"\d", tag))
        ):
            problems.append(f"{s.id}: tag {tag!r} can move; pin a release tag")
        if kind == "github-release" and not (
            s.table.get("repo") and s.table.get("tag") and s.table.get("asset")
        ):
            problems.append(f"{s.id}: github-release needs repo, tag and asset")
        if kind in BROWSER_PACKAGES:
            problems += _browser_problems(s)
        # Every pypi entry is installed into a group venv, whatever its section, so the
        # licence gate covers [browsers] pypi entries too; every browser needs one.
        gated = (s.section == "engines" and kind != "remote") or kind == "pypi"
        gated = gated or s.section == "browsers"
        if gated and (p := licence_problem(s)):
            problems.append(p)
    if not problems:
        problems += shared_group_problems(cfg)
    if problems:
        raise ConfigError("; ".join(problems))
