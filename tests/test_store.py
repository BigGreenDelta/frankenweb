import json
from pathlib import Path

import pytest

from frankenweb import lock, store
from frankenweb.kinds import github_release, pypi
from frankenweb.util import tree_sha256


@pytest.fixture
def fake_engines(monkeypatch, paths):
    monkeypatch.setattr(pypi, "lock_project", lambda project: None)
    monkeypatch.setattr(
        github_release,
        "write_and_lock",
        lambda specs, d: (
            d.mkdir(parents=True, exist_ok=True),
            (d / "mise.lock").write_text("x"),
            {s.id: {"asset_sha256": "11" * 32, "resolved": "v1"} for s in specs},
        )[2],
    )
    built: list[str] = []

    def sync_group(store_dir: Path, group, project, wheel):
        venv = store_dir / "engines" / f"group-{group}" / pypi.venv_key(project, wheel)
        if not (venv / ".fw-complete").exists():
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("#!/bin/sh\n")
            (venv / ".fw-tree").write_text(tree_sha256(venv))
            (venv / ".fw-complete").write_text("")
            built.append(group)
        return venv, (venv / ".fw-tree").read_text()

    def sync_release(spec, mise_dir, store_dir):
        d = store_dir / "mise" / "installs" / spec.id / "1"
        d.mkdir(parents=True, exist_ok=True)
        (d / spec.id).write_text("binary")
        return d, tree_sha256(d)

    monkeypatch.setattr(pypi, "sync_group", sync_group)
    monkeypatch.setattr(github_release, "sync", sync_release)
    dist = paths.defaults / "dist"
    dist.mkdir()
    (dist / "frankenweb-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
    return built


def test_first_sync_goes_live_second_stays_beside(paths, fake_engines):
    lock.make(paths, local=False)
    first = store.sync(paths)
    assert first.created and first.activated
    assert store.read_pointer(paths, "current") == first.genid
    again = store.sync(paths)
    assert again.genid == first.genid and not again.created
    # his override: a new generation is built beside the live one, not made live
    (paths.local / "engines.local.toml").write_text("[engines.bin]\nenabled = true\n")
    lock.make(paths, local=True)
    second = store.sync(paths)
    assert second.genid != first.genid and second.created and not second.activated
    assert store.read_pointer(paths, "current") == first.genid
    doc = store.resolved(paths, second.genid)
    assert "bin" in doc["engines"] and doc["engines"]["bin"]["kind"] == "github-release"
    assert fake_engines == ["core"]  # the core venv is shared, not rebuilt
    # flip and roll back
    assert store.use(paths, second.genid[:6]) == second.genid
    assert store.read_pointer(paths, "previous") == first.genid
    assert store.use(paths, "previous") == first.genid


def test_sync_refuses_changed_native_lock(paths, fake_engines):
    lock.make(paths, local=False)
    (paths.defaults / "uv.lock").write_text((paths.defaults / "uv.lock").read_text() + "\n#x\n")
    with pytest.raises(store.StoreError, match="does not match"):
        store.sync(paths)


def test_verify_detects_changed_tree(paths, fake_engines):
    lock.make(paths, local=False)
    res = store.sync(paths)
    assert store.verify(paths) == []
    venv = Path(store.resolved(paths)["groups"]["core"]["venv"])
    (venv / "bin" / "python").write_text("tampered")
    assert any("changed" in p for p in store.verify(paths, res.genid))


def test_use_unknown_and_no_previous(paths, make_gen):
    with pytest.raises(store.StoreError, match="no previous"):
        store.use(paths, "previous")
    make_gen("aaaa1111")
    with pytest.raises(store.StoreError, match="matches 0"):
        store.use(paths, "bbbb")


def test_gc_keeps_live_and_previous(paths, make_gen):
    import os
    import time

    for i, g in enumerate(["g1", "g2", "g3", "g4"]):
        make_gen(g)
        t = time.time() - 100 + i
        os.utime(paths.gen_dir / g, (t, t))
    store.set_current(paths, "g1")
    store.set_current(paths, "g2")  # previous = g1
    dropped = store.gc(paths, keep=1)
    left = {g.name for g in store.generations(paths)}
    assert left == {"g1", "g2", "g4"} and dropped == ["g3"]


def test_pointer_written_atomically(paths, make_gen):
    make_gen("abc")
    store.set_current(paths, "abc")
    assert (paths.store / "current").read_text() == "abc\n"
    assert not list(paths.store.glob(".current.tmp-*"))
    assert json.loads((paths.gen_dir / "abc" / "resolved.json").read_text())["genid"] == "abc"
