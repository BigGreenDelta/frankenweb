"""The committed engines.lock must match the committed config and native locks."""

import tomllib
from pathlib import Path

from frankenweb import config, lock
from frankenweb.paths import Paths
from frankenweb.util import sha256_file

ROOT = Path(__file__).parent.parent


def _paths(tmp_path: Path) -> Paths:
    return Paths(
        defaults=ROOT,
        local=tmp_path / "no-local",
        store=tmp_path / "s",
        cache=tmp_path / "c",
        data=tmp_path / "d",
        run=tmp_path / "r",
    )


def test_engines_lock_matches_config_and_native_locks(tmp_path):
    cfg, lk = lock.choose(_paths(tmp_path))
    assert not lk.is_local
    assert lk.data["config_sha256"] == cfg.sha256
    assert lk.data["groups"]["core"]["uv_lock_sha256"] == sha256_file(ROOT / "uv.lock"), (
        "uv.lock changed: run uv run fw engines lock"
    )
    mise = ROOT / "engines" / "mise" / "mise.lock"
    assert lk.data["groups"]["mise"]["mise_lock_sha256"] == sha256_file(mise)


def test_core_pins_match_pyproject():
    cfg = config.load(_paths(Path("/nonexistent")), use_local=False)
    with (ROOT / "uv.lock").open("rb") as f:
        versions = {p["name"]: p.get("version") for p in tomllib.load(f)["package"]}
    for spec in cfg.specs():
        if spec.kind == "pypi" and spec.group == "core":
            name = spec.table["package"].split("[")[0]
            assert versions[name] == spec.table["version"].lstrip("="), spec.id


def test_browser_pins_follow_the_core_uv_lock(tmp_path):
    """Each browser entry follows the version the core uv.lock pins, for the install
    arguments the config names, with a tree hash per revision folder."""
    cfg, lk = lock.choose(_paths(tmp_path))
    with (ROOT / "uv.lock").open("rb") as f:
        versions = {p["name"]: p.get("version") for p in tomllib.load(f)["package"]}
    specs = [s for s in cfg.specs() if s.kind in config.BROWSER_PACKAGES]
    assert specs, "no browsers declared"
    for s in specs:
        e = lk.data["browsers"][s.id]
        pkg = config.BROWSER_PACKAGES[s.kind]
        assert e["follows"] == f"{pkg}=={versions[pkg]}", "run uv run fw engines lock"
        assert e["install"] == s.table["install"]
        assert e["revisions"] and all(len(h) == 64 for h in e["revisions"].values())
