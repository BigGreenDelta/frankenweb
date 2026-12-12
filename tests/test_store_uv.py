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


def _project(base: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A one-package group, locked against the store's own pinned interpreter (a host
    may have no other 3.14.10)."""
    store = base / "store"
    pypi.python_dir(store)
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(store / "python"))
    monkeypatch.setenv("UV_PYTHON_PREFERENCE", "only-managed")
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


def test_an_edited_cache_entry_does_not_reach_a_rebuild(base, monkeypatch):
    """Append to the unpacked uv cache entry, force a rebuild: the venv is original."""
    store, project = base / "store", _project(base, monkeypatch)
    venv, tree = pypi.sync_group(store, "t", project, None)
    original = _six(venv).read_text()
    cached = [p for p in (store / "uv-cache").rglob("six.py") if p.is_file()]
    assert cached
    for p in cached:
        with p.open("a") as f:
            f.write('print("CACHE TAMPERED")\n')
    with _six(venv).open("a") as f:
        f.write("# force a rebuild\n")
    pypi.sync_group(store, "t", project, None)
    assert _six(venv).read_text() == original
    assert not any("CACHE TAMPERED" in p.read_text() for p in (store / "uv-cache").rglob("six.py"))


def test_a_hardlinked_venv_from_an_older_fw_is_rebuilt_as_copies(base, monkeypatch):
    store, project = base / "store", _project(base, monkeypatch)
    real = pypi._uv_env
    monkeypatch.setattr(
        pypi, "_uv_env", lambda s=None: {**real(s), "UV_LINK_MODE": "hardlink"} if s else real(s)
    )
    venv, _ = pypi.sync_group(store, "t", project, None)
    assert pypi.shares_inodes(venv)
    monkeypatch.setattr(pypi, "_uv_env", real)
    pypi.sync_group(store, "t", project, None)
    assert not pypi.shares_inodes(venv)


def test_an_old_hardlinked_venv_edit_does_not_reach_a_new_build(base, monkeypatch):
    """G1 migration: an older fw built group a with hardlinks, and an in-place edit of
    it changed the shared cache. A first build of another venv must not copy it."""
    store, project = base / "store", _project(base, monkeypatch)
    real = pypi._uv_env
    monkeypatch.setattr(
        pypi, "_uv_env", lambda s=None: {**real(s), "UV_LINK_MODE": "hardlink"} if s else real(s)
    )
    a, _ = pypi.sync_group(store, "a", project, None)
    original = _six(a).read_text()
    (store / pypi.CACHE_COPIES_MARKER).unlink()  # the store predates copy mode
    with _six(a).open("a") as f:
        f.write('print("TAMPERED")\n')
    monkeypatch.setattr(pypi, "_uv_env", real)
    b, _ = pypi.sync_group(store, "b", project, None)
    assert _six(b).read_text() == original
