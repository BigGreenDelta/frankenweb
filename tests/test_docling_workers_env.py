"""DOCLING_WORKERS reaches the Core the launcher starts, live or staged."""

import os
from pathlib import Path

import pytest
import yaml

from frankenweb.engines import docling
from frankenweb.launcher import Launcher
from frankenweb.paths import Paths

ROOT = Path(__file__).resolve().parents[1]


def launcher(tmp_path: Path) -> Launcher:
    # Only the environment builders run: no sockets, children or token.
    found = Launcher.__new__(Launcher)
    found.paths = Paths(*([tmp_path] * 6))
    found._rfd = -1
    found.fetch_op = False
    return found


def environments(tmp_path: Path) -> dict[str, dict[str, str]]:
    found = launcher(tmp_path)
    return {"core": found._env(), "stage": found._stage_env(found.paths)}


@pytest.mark.parametrize(("cpus", "setting"), [(512, "1"), (64, "1"), (2, "3"), (8, "3")])
def test_explicit_workers_reach_core_and_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cpus: int, setting: str
) -> None:
    monkeypatch.setattr(docling.os, "process_cpu_count", lambda: cpus)
    monkeypatch.setattr(os, "environ", {"PATH": "/usr/bin", "DOCLING_WORKERS": setting})
    for name, env in environments(tmp_path).items():
        assert env.get("DOCLING_WORKERS") == setting, name
        assert docling.workers(env) == int(setting), name


@pytest.mark.parametrize("setting", [None, "", "0", "many"])
def test_missing_or_invalid_workers_give_one_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None
) -> None:
    monkeypatch.setattr(docling.os, "process_cpu_count", lambda: 512)
    source = {"PATH": "/usr/bin"}
    if setting is not None:
        source["DOCLING_WORKERS"] = setting
    monkeypatch.setattr(os, "environ", source)
    for name, env in environments(tmp_path).items():
        assert env.get("DOCLING_WORKERS") == setting, name
        assert docling.workers(env) == 1, name


def test_only_the_docling_setting_is_added(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = {
        "PATH": "/usr/bin",
        "DOCLING_WORKERS": "3",
        "OCR_WORKERS": "4",
        "DOCLING_TOKEN": "canary",
        "UNRELATED_SETTING": "canary",
    }
    monkeypatch.setattr(os, "environ", source)
    for name, env in environments(tmp_path).items():
        assert env["DOCLING_WORKERS"] == "3", name
        for key in ("OCR_WORKERS", "DOCLING_TOKEN", "UNRELATED_SETTING"):
            assert key not in env, (name, key)


def test_compose_passes_the_setting_to_the_launcher() -> None:
    compose = yaml.safe_load((ROOT / "deploy" / "compose.yaml").read_text())
    web = compose["services"]["web"]
    assert web["command"][0] == "fw-launcher"
    # Unset in the shell, Compose delivers an empty value, which means one slot.
    assert web["environment"]["DOCLING_WORKERS"] == "${DOCLING_WORKERS:-}"
    assert docling.workers({"DOCLING_WORKERS": ""}) == 1
    for service, spec in compose["services"].items():
        if service != "web":
            assert "DOCLING_WORKERS" not in (spec.get("environment") or {}), service
