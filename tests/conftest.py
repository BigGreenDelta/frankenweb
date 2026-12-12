import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from frankenweb.paths import Paths

BASE_TOML = """
schema = 1

[defaults]
update = "patch"

[engines.http]
kind = "pypi"
group = "core"
package = "scrapling[fetchers]"
version = "==0.5.1"
entry = "frankenweb.engines.scrapling:HttpEngine"
licence = "BSD-3-Clause"
cost = "free"

[engines.bin]
kind = "github-release"
repo = "example/bin"
tag = "v1.2.3"
asset = { linux-x64 = "bin-linux.tar.gz" }
licence = "Apache-2.0"
cost = "free"
update = "strict"
enabled = false
"""


@pytest.fixture
def paths(tmp_path: Path) -> Iterator[Paths]:
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "engines.toml").write_text(BASE_TOML)
    (defaults / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n')
    (defaults / "uv.lock").write_text(
        'version = 1\nrequires-python = ">=3.14"\n\n'
        '[[package]]\nname = "scrapling"\nversion = "0.5.1"\n'
    )
    run = Path(f"/tmp/fwt-{os.getpid()}-{tmp_path.name[-8:]}")  # noqa: S108 - AF_UNIX path limit
    p = Paths(
        defaults=defaults,
        local=tmp_path / "local",
        store=tmp_path / "store",
        cache=tmp_path / "cache",
        data=tmp_path / "data",
        run=run,
    )
    p.local.mkdir()
    yield p
    shutil.rmtree(run, ignore_errors=True)


def fake_python(paths: Paths) -> dict:
    """A stand-in for the pinned interpreter in the store, as resolved.json records it."""
    from frankenweb.kinds import pypi

    py = paths.store / "python" / f"cpython-{pypi.PYTHON}-linux-x86_64-gnu"
    if not py.is_dir():
        (py / "bin").mkdir(parents=True)
        (py / "bin" / "python3.14").write_text("#!/bin/sh\n")
        (py / "lib").mkdir()
        (py / "lib" / "os.py").write_text("# stdlib\n")
        pypi.python_marker(py).write_text(pypi.python_tree(py) + "\n")
    return {"version": pypi.PYTHON, "path": str(py), "tree_sha256": pypi.python_tree(py)}


def write_gen(paths: Paths, genid: str, doc: dict | None = None) -> None:
    g = paths.gen_dir / genid
    g.mkdir(parents=True)
    doc = doc or {"genid": genid, "groups": {}, "engines": {}}
    doc.setdefault("python", fake_python(paths))
    doc.setdefault("core_wheel", fake_wheel(paths))
    (g / "resolved.json").write_text(json.dumps(doc))


def fake_wheel(paths: Paths) -> dict:
    from frankenweb.util import sha256_bytes

    data = b"wheel"
    digest = sha256_bytes(data)
    name = "frankenweb-0.1.0-py3-none-any.whl"
    dest = paths.store / "cas" / "sha256" / digest[:2] / digest / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return {"name": name, "sha256": digest}


@pytest.fixture
def make_gen(paths: Paths):
    return lambda genid, doc=None: write_gen(paths, genid, doc)
