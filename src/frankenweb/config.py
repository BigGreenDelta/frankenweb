"""engines.toml plus engines.local.toml, merged in memory only.

The repo side holds the CI-tested defaults; his side changes them table by
table: a key in the local file replaces the same key, a new table adds an
engine. The merged config is never written to disk; `fw engines config --show`
prints it.
"""

import copy
import hashlib
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
SUPPORTED = {"pypi", "github-release", "remote"}
UPDATE_RULES = {"strict", "patch", "minor"}
RUN_MODES = {"inproc", "worker", "server", "service", "remote", "wasm"}
COSTS = {"free", "free-remote", "metered", "paid"}
# SPDX ids that may run in-process (imported into the core or a worker).
INPROC_LICENCES = ("MIT", "BSD", "Apache-2.0", "ISC", "MPL-2.0", "PSF", "Unlicense")
BOUNDARY_ONLY = ("AGPL", "GPL", "SSPL")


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
            out[top] = copy.deepcopy(value)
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
    return cfg


def licence_problem(spec: EngineSpec) -> str | None:
    """The licence gate: copyleft engines only across a process or network boundary."""
    lic = str(spec.get("licence", ""))
    if not lic:
        return f"{spec.id}: no licence recorded"
    if spec.run_mode not in {"inproc", "worker", "wasm"}:
        return None
    if lic.upper().startswith(BOUNDARY_ONLY):
        return f"{spec.id}: {lic} may only run as server, service or remote, not {spec.run_mode}"
    if lic.startswith("LGPL") or lic.startswith(INPROC_LICENCES):
        return None
    return f"{spec.id}: licence {lic} is not on the in-process allowlist"


def validate(cfg: Config) -> None:
    problems: list[str] = []
    if cfg.merged.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")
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
        if s.enabled and kind not in SUPPORTED:
            problems.append(f"{s.id}: kind {kind} is not supported yet; set enabled = false")
        if kind == "pypi" and not (s.table.get("package") and s.table.get("version")):
            problems.append(f"{s.id}: pypi needs package and version")
        if kind == "github-release" and not (
            s.table.get("repo") and s.table.get("tag") and s.table.get("asset")
        ):
            problems.append(f"{s.id}: github-release needs repo, tag and asset")
        if s.section == "engines" and kind != "remote" and (p := licence_problem(s)):
            problems.append(p)
    if problems:
        raise ConfigError("; ".join(problems))
