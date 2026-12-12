"""The store against real uv: shared inodes and the uv cache (G1).

These install real packages from PyPI and the pinned interpreter, so CI skips them
(marker `uv`); scripts/host-check.sh runs them. FW_UV_TEST_DIR picks a roomy base
directory (the interpreter alone is about 100 MB).
"""

import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from frankenweb.kinds import pypi

pytestmark = pytest.mark.uv


@pytest.fixture
def base() -> Iterator[Path]:
    root = os.environ.get("FW_UV_TEST_DIR")
    d = Path(tempfile.mkdtemp(prefix="fw-uv-", dir=root))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _project_env(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = base / "store"
    pypi.python_dir(store)
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(store / "python"))
    monkeypatch.setenv("UV_PYTHON_PREFERENCE", "only-managed")


def _project(base: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A one-package group, locked against the store's own pinned interpreter (a host
    may have no other 3.14.10)."""
    _project_env(base, monkeypatch)
    project = base / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        f'[project]\nname = "fw-group-t"\nversion = "0"\n'
        f'requires-python = "=={pypi.PYTHON}.*"\ndependencies = ["six==1.17.0"]\n\n'
        f'[tool.uv]\npackage = false\nexclude-newer = "{pypi.EXCLUDE_NEWER}"\n'
    )
    pypi.lock_project(project)
    return project


def _six(venv: Path) -> Path:
    return venv / "lib" / "python3.14" / "site-packages" / "six.py"


def test_an_in_place_venv_edit_does_not_survive_the_rebuild(base, monkeypatch):
    """The reviewer's probe: append to a venv file, sync, the original is back."""
    store, project = base / "store", _project(base, monkeypatch)
    venv, tree = pypi.sync_group(store, "t", project, None)
    original = _six(venv).read_text()
    assert not pypi.shares_inodes(venv)
    with _six(venv).open("a") as f:
        f.write('print("TAMPERED")\n')
    venv2, tree2 = pypi.sync_group(store, "t", project, None)
    assert venv2 == venv and _six(venv).read_text() == original and tree2 == tree


def _as_older_fw(monkeypatch: pytest.MonkeyPatch, hardlink: bool) -> None:
    """Build the way an older fw did: from the uv cache, optionally with hardlinks."""
    real_run, real_env = pypi.run, pypi._uv_env

    def run(argv, **kw):
        return real_run([a for a in argv if a != "--no-cache"], **kw)

    def env(s=None):
        e = real_env(s)
        return {**e, "UV_LINK_MODE": "hardlink"} if s and hardlink else e

    monkeypatch.setattr(pypi, "run", run)
    monkeypatch.setattr(pypi, "_uv_env", env)


def _tamper_cache(store: Path) -> None:
    cached = [p for p in (store / "uv-cache").rglob("six.py") if p.is_file()]
    assert cached
    for p in cached:
        with p.open("a") as f:
            f.write('print("CACHE TAMPERED")\n')


def test_an_edited_cache_entry_does_not_reach_a_rebuild(base, monkeypatch):
    """Append to the unpacked uv cache entry, force a rebuild: the venv is original."""
    store = base / "store"
    with monkeypatch.context() as m:
        project = _project(base, m)
        _as_older_fw(m, hardlink=False)
        venv, _ = pypi.sync_group(store, "t", project, None)
        original = _six(venv).read_text()
    with monkeypatch.context() as m:
        _project_env(base, m)
        _tamper_cache(store)
        with _six(venv).open("a") as f:
            f.write("# force a rebuild\n")
        pypi.sync_group(store, "t", project, None)
    assert _six(venv).read_text() == original


def test_a_hardlinked_venv_from_an_older_fw_is_rebuilt_as_copies(base, monkeypatch):
    store = base / "store"
    with monkeypatch.context() as m:
        project = _project(base, m)
        _as_older_fw(m, hardlink=True)
        venv, _ = pypi.sync_group(store, "t", project, None)
        assert pypi.shares_inodes(venv)
    with monkeypatch.context() as m:
        _project_env(base, m)
        pypi.sync_group(store, "t", project, None)
    assert not pypi.shares_inodes(venv)


def test_an_old_hardlinked_venv_edit_does_not_reach_a_new_build(base, monkeypatch):
    """G1 migration: an older fw built group a with hardlinks, and an in-place edit of
    it changed the shared cache. A first build of another venv must not copy it."""
    store = base / "store"
    with monkeypatch.context() as m:
        project = _project(base, m)
        _as_older_fw(m, hardlink=True)
        a, _ = pypi.sync_group(store, "a", project, None)
        original = _six(a).read_text()
        with _six(a).open("a") as f:
            f.write('print("TAMPERED")\n')
    with monkeypatch.context() as m:
        _project_env(base, m)
        b, _ = pypi.sync_group(store, "b", project, None)
    assert _six(b).read_text() == original


def test_a_direct_cache_edit_does_not_reach_a_first_build(base, monkeypatch):
    """N1: edit the unpacked uv cache entry, then build a new venv (what a new lock's
    first build does): it gets the original."""
    store = base / "store"
    with monkeypatch.context() as m:
        project = _project(base, m)
        _as_older_fw(m, hardlink=False)
        a, _ = pypi.sync_group(store, "a", project, None)
        original = _six(a).read_text()
    with monkeypatch.context() as m:
        _project_env(base, m)
        _tamper_cache(store)
        b, _ = pypi.sync_group(store, "b", project, None)
    assert _six(b).read_text() == original
