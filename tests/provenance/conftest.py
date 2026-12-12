"""Shared fixtures for the provenance tools' tests.

The tools are standalone uv scripts under ``tools/provenance``, not a
package, so the tests load them by path.
"""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOLS = REPO / "tools" / "provenance"


def _load(name: str, path: Path) -> ModuleType:
    loader = SourceFileLoader(name, str(path))
    spec = spec_from_loader(name, loader)
    assert spec is not None
    module = module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look the module up by name
    loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def copycheck() -> ModuleType:
    return _load("fw_copycheck", TOOLS / "copycheck.py")


@pytest.fixture(scope="session")
def provenance() -> ModuleType:
    return _load("fw_provenance", TOOLS / "provenance.py")


@pytest.fixture
def git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetic git: no user or system config, fixed identity."""
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
