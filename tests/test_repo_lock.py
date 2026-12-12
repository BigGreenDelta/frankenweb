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
