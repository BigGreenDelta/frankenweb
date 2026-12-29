import tomllib
from pathlib import Path

import pytest

from frankenweb import config, lock
from frankenweb.kinds import github_release, pypi


@pytest.fixture(autouse=True)
def offline_lockers(monkeypatch):
    monkeypatch.setattr(pypi, "lock_project", lambda project: None)

    def fake_mise(specs, mise_dir):
        mise_dir.mkdir(parents=True, exist_ok=True)
        (mise_dir / "mise.lock").write_text("# fake\n" + ",".join(s.id for s in specs))
        return {
            s.id: {
                "mise_lock_entry": f"github:{s.table['repo']}",
                "asset": "a",
                "asset_sha256": "00" * 32,
                "url": "u",
                "provenance": "test",
            }
            for s in specs
        }

    monkeypatch.setattr(github_release, "write_and_lock", fake_mise)


def test_repo_lock_records_every_engine(paths):
    out = lock.make(paths, local=False)
    lk = lock.read(out, False)
    assert lk.data["engines"]["http"]["resolved"] == "scrapling==0.5.1"
    assert lk.data["engines"]["bin"]["asset_sha256"] == "00" * 32
    assert lk.data["groups"]["core"]["source"] == "defaults"
    assert "mise_lock_sha256" in lk.data["groups"]["mise"]
    cfg, chosen = lock.choose(paths)
    assert chosen.path == out and not chosen.is_local


def test_identity_ignores_timestamp(paths):
    a = lock.read(lock.make(paths, local=False), False)
    data = dict(a.data, generated="1999-01-01T00:00:00Z")
    assert lock.Lock(a.path, data, False).identity == a.identity


def test_config_pin_must_match_uv_lock(paths):
    text = (paths.defaults / "engines.toml").read_text().replace("==0.5.1", "==0.9.9")
    (paths.defaults / "engines.toml").write_text(text)
    with pytest.raises(lock.LockError, match="resolved 0.5.1"):
        lock.make(paths, local=False)


def test_stale_lock_is_refused(paths):
    lock.make(paths, local=False)
    (paths.local / "engines.local.toml").write_text("[engines.bin]\nenabled = true\n")
    with pytest.raises(lock.LockError, match="lock --local"):
        lock.choose(paths)


def test_local_lock_is_used_and_tied_to_base(paths):
    lock.make(paths, local=False)
    (paths.local / "engines.local.toml").write_text("[engines.bin]\nenabled = true\n")
    out = lock.make(paths, local=True)
    assert out == paths.local / "engines.local.lock"
    assert (paths.local / "mise" / "mise.lock").is_file()
    _cfg, chosen = lock.choose(paths)
    assert chosen.is_local
    # defaults drift: the repo lock moves, the local lock must be redone
    base = paths.defaults / "engines.lock"
    base.write_text(base.read_text() + "\n# moved\n")
    with pytest.raises(lock.LockError, match="older engines.lock"):
        lock.choose(paths)


def test_local_lock_needs_local_file(paths):
    lock.make(paths, local=False)
    with pytest.raises(lock.LockError, match="no engines.local.toml"):
        lock.make(paths, local=True)


def test_local_core_project_needs_no_version_file(paths):
    """The repo's version sits in src/, which <local>/groups/core does not have."""
    root = Path(__file__).parent.parent
    base = config.load(paths, use_local=False)
    (paths.local / "engines.local.toml").write_text('[engines.http]\nversion = "==0.5.0"\n')
    target = pypi.core_project_for_local(config.load(paths), base, root, paths.local)
    project = tomllib.loads((target / "pyproject.toml").read_text())["project"]
    assert project["version"] == "0" and "dynamic" not in project
    assert "scrapling[fetchers]==0.5.0" in project["dependencies"]
