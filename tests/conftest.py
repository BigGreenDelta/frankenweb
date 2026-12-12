import json
import os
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
    if run.exists():
        for f in run.iterdir():
            f.unlink()
        run.rmdir()


def write_gen(paths: Paths, genid: str, doc: dict | None = None) -> None:
    g = paths.gen_dir / genid
    g.mkdir(parents=True)
    (g / "resolved.json").write_text(
        json.dumps(doc or {"genid": genid, "groups": {}, "engines": {}})
    )


@pytest.fixture
def make_gen(paths: Paths):
    return lambda genid, doc=None: write_gen(paths, genid, doc)
