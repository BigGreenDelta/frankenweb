import hashlib
import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from frankenweb import lock, store, util
from frankenweb.kinds import cargo, github_release, pypi
from frankenweb.paths import Paths
from frankenweb.util import tree_hashes, tree_sha256

INSTALLS: list[bool] = []


def fake_install(store_dir: Path, reinstall: bool) -> None:
    """Stand-in for `uv python install`: lays down a clean interpreter tree."""
    py = store_dir / "python" / f"cpython-{pypi.PYTHON}-linux-x86_64-gnu"
    INSTALLS.append(reinstall)
    if py.is_dir() and not reinstall:
        return
    if py.is_dir():
        shutil.rmtree(py)
    (py / "bin").mkdir(parents=True)
    (py / "bin" / "python3.14").write_text("#!/bin/sh\n")
    (py / "lib").mkdir()
    (py / "lib" / "os.py").write_text("# stdlib\n")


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
    monkeypatch.setattr(pypi, "_install_python", fake_install)
    python_dir = pypi.python_dir

    def sync_group(store_dir: Path, group, project, wheel, *, verified_python=None):
        venv = store_dir / "engines" / f"group-{group}" / pypi.venv_key(project, wheel)
        if not (venv / ".fw-complete").exists():
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").symlink_to(
                (verified_python or python_dir(store_dir)) / "bin" / "python3.14"
            )
            (venv / ".fw-tree").write_text(tree_sha256(venv))
            (venv / ".fw-complete").write_text("")
            built.append(group)
        return venv, (venv / ".fw-tree").read_text()

    def sync_release(spec, mise_dir, store_dir):
        d = github_release.install_path(spec, store_dir)
        d.mkdir(parents=True, exist_ok=True)
        (d / spec.id).write_text("binary")
        return d, tree_sha256(d)

    monkeypatch.setattr(pypi, "sync_group", sync_group)
    monkeypatch.setattr(github_release, "sync", sync_release)
    dist = paths.defaults / "dist"
    dist.mkdir()
    (dist / "frankenweb-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
    return built


@pytest.mark.usefixtures("fake_engines")
def test_optional_cargo_generation_and_integrity(paths: Paths) -> None:
    root = Path(__file__).parents[1]
    recipe = paths.defaults / cargo.RECIPE
    shutil.copytree(root / cargo.RECIPE, recipe)
    block = (root / "engines.toml").read_text().split("[engines.firecrawl-local]")[1]
    with (paths.defaults / "engines.toml").open("a") as f:
        f.write("\n[engines.firecrawl-local]" + block.split("\n\n")[0])
    lock.make(paths, local=False)
    first = store.sync(paths)
    assert "path" not in store.resolved(paths)["engines"][cargo.NAME]
    source = paths.local / cargo.NAME
    source.mkdir()
    with pytest.raises(store.StoreError, match="invalid build"):
        store.sync(paths)
    (source / cargo.NAME).write_bytes(b"fixture")
    (source / cargo.LAUNCHER).write_text("must never run")
    (source / "recipe.sha256").write_text(cargo.lock_entry(paths.defaults)["recipe_sha256"])
    from frankenweb.util import sha256_bytes

    digest = sha256_bytes(b"fixture")
    (source / "firecrawl-local.sha256").write_text(f"{digest}  firecrawl-local\n")
    second = store.sync(paths)
    assert first.genid != second.genid and not second.activated
    assert not store.sync(paths).created
    entry = store.resolved(paths, second.genid)["engines"][cargo.NAME]
    installed = Path(entry["path"])
    assert entry["binary_sha256"] == digest
    assert (installed / cargo.LAUNCHER).read_bytes() == (recipe / "entrypoint.sh").read_bytes()
    (installed / cargo.NAME).write_bytes(b"changed")
    assert store.verify(paths, second.genid)
    assert store.sync(paths).created
    assert (installed / cargo.NAME).read_bytes() == b"fixture"
    assert not store.verify(paths, second.genid)
    (source / cargo.NAME).write_bytes(b"changed")
    with pytest.raises(store.StoreError, match="checksum"):
        store.sync(paths)
    updated = sha256_bytes(b"changed")
    (source / "firecrawl-local.sha256").write_text(f"{updated}  firecrawl-local\n")
    third = store.sync(paths, activate="no", stage_live=first.genid)
    assert third.genid not in {first.genid, second.genid} and not third.activated
    assert store.resolved(paths, third.genid)["engines"][cargo.NAME]["binary_sha256"] == updated
    assert (installed / cargo.NAME).read_bytes() == b"fixture"
    assert store.read_pointer(paths, "current") == first.genid
    (recipe / "entrypoint.sh").write_text("changed")
    with pytest.raises(store.StoreError, match="recipe differs"):
        store.sync(paths)


@pytest.mark.parametrize("damage", ["stdlib", "marker", "bytecode", "venv", "pointer", "none"])
def test_stage_leaves_live_files_intact(paths, fake_engines, damage, monkeypatch):
    (paths.local / "engines.local.toml").write_text("[engines.bin]\nenabled = true\n")
    lock.make(paths, local=False)
    lock.make(paths, local=True)
    live = store.sync(paths).genid
    old = store.resolved(paths, live)
    py = Path(old["python"]["path"])
    venv = Path(old["groups"]["core"]["venv"])
    install = Path(old["engines"]["bin"]["path"])
    if damage == "stdlib":
        (py / "lib/os.py").write_text("changed")
    elif damage == "venv":
        (venv / "extra.py").write_text("changed")
    elif damage == "marker":
        pypi.python_marker(py).write_text("changed")
    elif damage == "bytecode":
        (py / "__pycache__").mkdir()
        (py / "__pycache__/old.pyc").write_text("changed")
    (paths.local / "engines.local.toml").write_text(
        '[engines.bin]\nenabled = true\n[engines.http]\nupdate = "strict"\n'
    )
    lock.make(paths, local=True)

    def snapshot():
        return {
            f: (f.stat().st_ino, f.stat().st_mtime_ns, f.read_bytes())
            for d in [py.parent, venv, install, paths.gen_dir / live]
            for f in d.rglob("*")
            if f.is_file()
        }

    before = snapshot()
    monkeypatch.setattr(pypi, "python_dir", lambda *_: pytest.fail("live interpreter repair"))
    monkeypatch.setattr(github_release, "sync", lambda *_: pytest.fail("shared release reinstall"))
    if damage == "none":
        new = store.sync(paths, activate="no", stage_live=live)
        assert new.genid != live and not new.activated and not store.verify(paths, new.genid)
    else:
        with pytest.raises(store.StoreError):
            store.sync(paths, activate="no", stage_live="wrong" if damage == "pointer" else live)
    assert snapshot() == before
    assert (
        store.read_pointer(paths, "current") == live
        and store.read_pointer(paths, "previous") is None
    )


@pytest.mark.usefixtures("fake_engines")
def test_stage_rejects_verified_generation_after_pointer_flip(paths: Paths) -> None:
    lock.make(paths, local=False)
    observed = store.sync(paths).genid
    (paths.local / "engines.local.toml").write_text('[engines.http]\nupdate = "strict"\n')
    lock.make(paths, local=True)
    current = store.sync(paths, activate="yes").genid
    assert current != observed and not store.verify(paths, observed)

    with pytest.raises(store.StoreError, match="unchanged, verified live generation"):
        store.sync(paths, activate="no", stage_live=observed)
    assert store.read_pointer(paths, "current") == current
    assert store.read_pointer(paths, "previous") == observed


@pytest.mark.usefixtures("fake_engines")
def test_stage_refuses_changed_asset_at_live_install(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    (paths.local / "engines.local.toml").write_text("[engines.bin]\nenabled = true\n")
    lock.make(paths, local=False)
    candidate = lock.make(paths, local=True)
    live = store.sync(paths).genid
    # Same release path, different asset digest in the candidate lock.
    digest = store.resolved(paths, live)["engines"]["bin"]["asset_sha256"]
    candidate.write_text(candidate.read_text().replace(digest, "22" * 32))
    monkeypatch.setattr(github_release, "sync", lambda *_: pytest.fail("live release reinstall"))

    with pytest.raises(store.StoreError, match="overwrite a live install"):
        store.sync(paths, activate="no", stage_live=live)
    assert store.read_pointer(paths, "current") == live
    assert not store.verify(paths, live)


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


def test_verify_selected_engine_includes_its_group(paths, fake_engines):
    lock.make(paths, local=False)
    store.sync(paths)
    assert store.verify(paths, engines={"http"}) == []
    assert store.verify(paths, engines={"bin"}) == ["bin: not in this generation"]
    venv = Path(store.resolved(paths)["groups"]["core"]["venv"])
    (venv / "unexpected").touch()
    assert store.verify(paths, engines={"http"}) == ["group core: venv changed since sync"]


def test_use_unknown_and_no_previous(paths, make_gen):
    with pytest.raises(store.StoreError, match="no previous"):
        store.use(paths, "previous")
    make_gen("aaaa1111")
    with pytest.raises(store.StoreError, match="matches 0"):
        store.use(paths, "bbbb")


def test_gc_keeps_live_and_previous(paths, make_gen):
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


def _venv(paths):
    return Path(store.resolved(paths)["groups"]["core"]["venv"])


def test_verify_catches_a_planted_pyc(paths, fake_engines):
    """F3: bytecode caches are part of the tree hash."""
    lock.make(paths, local=False)
    store.sync(paths)
    cache = _venv(paths) / "lib" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "mod.cpython-314.pyc").write_bytes(b"planted")
    assert any("venv changed" in p for p in store.verify(paths))


def test_verify_covers_the_interpreter(paths, fake_engines):
    """F4: the pinned interpreter and its stdlib are hashed; the venv must link to it."""
    lock.make(paths, local=False)
    store.sync(paths)
    py = Path(store.resolved(paths)["python"]["path"])
    (py / "lib" / "os.py").write_text("# changed\n")
    assert any("interpreter changed" in p for p in store.verify(paths))


def test_verify_refuses_a_venv_on_another_interpreter(paths, fake_engines, tmp_path):
    lock.make(paths, local=False)
    store.sync(paths)
    link = _venv(paths) / "bin" / "python"
    link.unlink()
    link.symlink_to(tmp_path / "elsewhere" / "python3.14")
    problems = store.verify(paths)
    assert problems  # the link target is part of the tree hash, and the link check fails
    assert any("pinned interpreter" in p or "venv changed" in p for p in problems)


def test_sync_rehashes_a_reused_generation(paths, fake_engines, monkeypatch):
    """F5: a generation already in the store is verified again; a changed one is rebuilt."""
    lock.make(paths, local=False)
    first = store.sync(paths)
    calls = []
    real = store._build
    monkeypatch.setattr(store, "_build", lambda *a: calls.append(1) or real(*a))
    assert not store.sync(paths).created and calls == []
    (_venv(paths) / "bin" / "extra").write_text("tampered")
    again = store.sync(paths)
    assert again.genid == first.genid and again.created and calls == [1]


def test_sync_checks_native_locks_for_a_reused_generation(paths, fake_engines):
    """F5: uv.lock drift is refused even when the generation is already built."""
    lock.make(paths, local=False)
    store.sync(paths)
    (paths.defaults / "uv.lock").write_text((paths.defaults / "uv.lock").read_text() + "# drift\n")
    with pytest.raises(store.StoreError, match="does not match"):
        store.sync(paths)


def test_sync_refuses_a_changed_mise_lock(paths, fake_engines):
    (paths.local / "engines.local.toml").write_text("[engines.bin]\nenabled = true\n")
    lock.make(paths, local=False)
    lock.make(paths, local=True)
    store.sync(paths)
    mise_lock = lock.mise_dir(paths, True) / "mise.lock"
    if not mise_lock.is_file():
        mise_lock = lock.mise_dir(paths, False) / "mise.lock"
    mise_lock.write_text("changed")
    with pytest.raises(store.StoreError, match=r"mise\.lock does not match"):
        store.sync(paths)


def test_use_refuses_a_changed_generation(paths, fake_engines):
    lock.make(paths, local=False)
    res = store.sync(paths)
    (_venv(paths) / "bin" / "extra").write_text("tampered")
    with pytest.raises(store.StoreError, match="failed verify"):
        store.use(paths, res.genid)


def test_gc_keep_zero_keeps_only_live_and_previous(paths, make_gen):
    """F16"""
    import time

    for i, g in enumerate(["g1", "g2", "g3"]):
        make_gen(g)
        t = time.time() - 100 + i
        os.utime(paths.gen_dir / g, (t, t))
    store.set_current(paths, "g2")
    store.gc(paths, keep=0)
    assert {g.name for g in store.generations(paths)} == {"g2"}
    with pytest.raises(store.StoreError):
        store.gc(paths, keep=-1)


def test_half_written_generation_is_not_listed_or_usable(paths, make_gen):
    """F17"""
    make_gen("aaaa1111")
    tmp = paths.gen_dir / ".bbbb2222.tmp-99999999"
    tmp.mkdir()
    (tmp / "resolved.json").write_text("{")
    assert [g.name for g in store.generations(paths)] == ["aaaa1111"]
    with pytest.raises(store.StoreError):
        store.use(paths, ".")
    with pytest.raises(store.StoreError):
        store.use(paths, ".bbbb")


def test_stale_tmp_dirs_are_removed(paths, make_gen):
    """F18: a sync that died leaves .<key>.tmp-<pid>; the next gc or sync removes it."""

    dead = paths.engines_dir / "group-core" / ".abc.tmp-99999999"
    dead.mkdir(parents=True)
    live = paths.engines_dir / "group-core" / f".def.tmp-{os.getpid()}"
    live.mkdir()
    store.gc(paths)
    assert not dead.exists() and live.exists()


def _group_with_cache(tmp_path, monkeypatch):
    """sync_group with the real _build_venv and a fake uv: `uv pip sync` installs from
    the store's uv cache, unless it runs with --no-cache (fresh downloads)."""
    st = tmp_path / "store"
    py = st / "python" / f"cpython-{pypi.PYTHON}-x"
    (py / "bin").mkdir(parents=True)
    (py / "bin" / "python3.14").write_text("")
    monkeypatch.setattr(pypi, "python_dir", lambda _s: py)
    cache = st / "uv-cache" / "lib.py"
    cache.parent.mkdir(parents=True)
    cache.write_text("ok")
    builds: list[list[str]] = []

    def uv(argv, **_kw):
        argv = list(argv)
        if argv[:2] == ["uv", "venv"]:
            venv = Path(argv[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").symlink_to(py / "bin" / "python3.14")
        elif argv[:3] == ["uv", "pip", "sync"]:
            venv = Path(argv[argv.index("--python") + 1]).parent.parent
            (venv / "lib.py").write_text("ok" if "--no-cache" in argv else cache.read_text())
            builds.append(argv)
        return ""

    monkeypatch.setattr(pypi, "run", uv)
    project = tmp_path / "proj"
    project.mkdir()
    (project / "uv.lock").write_text("lock")
    return st, project, cache, builds


def test_sync_group_rebuilds_a_changed_venv(tmp_path, monkeypatch):
    """F5 inside the pypi kind: a reused venv is rehashed and rebuilt when it changed."""
    st, project, _cache, builds = _group_with_cache(tmp_path, monkeypatch)
    venv, tree = pypi.sync_group(st, "core", project, None)
    assert pypi.sync_group(st, "core", project, None) == (venv, tree) and len(builds) == 1
    (venv / "lib.py").write_text("tampered")
    with pytest.raises(pypi.ToolError, match="staging"):
        pypi.sync_group(st, "core", project, None, verified_python=pypi.python_dir(st))
    assert (venv / "lib.py").read_text() == "tampered" and len(builds) == 1
    venv2, tree2 = pypi.sync_group(st, "core", project, None)
    assert venv2 == venv and tree2 == tree and len(builds) == 2
    assert list(venv.parent.glob(".bad-*"))  # the changed tree is kept aside


def test_a_cache_edit_never_reaches_a_build(tmp_path, monkeypatch):
    """N1: a direct edit to the uv cache reaches neither a first build nor a rebuild."""
    st, project, cache, builds = _group_with_cache(tmp_path, monkeypatch)
    cache.write_text("TAMPERED")
    venv, tree = pypi.sync_group(st, "core", project, None)  # a first build (new lock)
    assert (venv / "lib.py").read_text() == "ok"
    (venv / "lib.py").write_text("TAMPERED")
    _, tree2 = pypi.sync_group(st, "core", project, None)
    assert (venv / "lib.py").read_text() == "ok" and tree2 == tree
    assert all("--no-cache" in b for b in builds)


def test_a_half_built_venv_is_set_aside_and_built_again(tmp_path, monkeypatch):
    """A venv dir without .fw-complete (a crashed sync) is quarantined, never reused."""
    st, project, _cache, builds = _group_with_cache(tmp_path, monkeypatch)
    dest = st / "engines" / "group-core" / pypi.venv_key(project, None)
    dest.mkdir(parents=True)
    (dest / "lib.py").write_text("half")
    venv, _ = pypi.sync_group(st, "core", project, None)
    assert venv == dest and (venv / "lib.py").read_text() == "ok" and len(builds) == 1
    assert (venv / ".fw-complete").is_file() and list(dest.parent.glob(".bad-*"))


def test_a_venv_sharing_files_with_the_cache_is_rebuilt(tmp_path, monkeypatch):
    """G1 migration: a venv built with hardlinks by an older fw is rebuilt once."""
    st, project, cache, builds = _group_with_cache(tmp_path, monkeypatch)
    venv, _ = pypi.sync_group(st, "core", project, None)
    (venv / "lib.py").unlink()
    os.link(cache, venv / "lib.py")
    assert pypi.shares_inodes(venv)
    pypi.sync_group(st, "core", project, None)
    assert len(builds) == 2 and not pypi.shares_inodes(venv)


def test_store_venvs_are_copies_and_uv_temp_files_stay_in_the_store(tmp_path):
    """G1: hardlinked venv files would share their inode with the uv cache. N4: uv
    unpacks --no-cache wheels into TMPDIR, which must be on the store volume."""
    env = pypi._uv_env(tmp_path)
    assert env["UV_LINK_MODE"] == "copy"
    assert env["TMPDIR"] == str(tmp_path / "tmp") and (tmp_path / "tmp").is_dir()
    assert stat.S_IMODE((tmp_path / "tmp").stat().st_mode) == 0o700


def test_an_existing_store_tmp_dir_is_tightened(tmp_path):
    """F1: a <store>/tmp left 0755 by an older fw becomes 0700."""
    (tmp_path / "tmp").mkdir(mode=0o755)
    (tmp_path / "tmp").chmod(0o755)
    pypi._uv_env(tmp_path)
    assert stat.S_IMODE((tmp_path / "tmp").stat().st_mode) == 0o700


def test_uv_pip_sync_requires_hashes_and_never_uses_the_cache(tmp_path, monkeypatch):
    """Mutation M13: only hash-pinned requirements. N1: every install runs --no-cache."""
    calls: list[list[str]] = []

    def run(argv, **_kw):
        calls.append(list(argv))
        if argv[:2] == ["uv", "venv"]:
            tmp = Path(argv[-1])
            (tmp / "bin").mkdir(parents=True)
            (tmp / "bin" / "python").symlink_to(py / "bin" / "python3.14")
        return ""

    py = tmp_path / "py"
    (py / "bin").mkdir(parents=True)
    monkeypatch.setattr(pypi, "run", run)
    wheel = tmp_path / "w.whl"
    pypi._build_venv(tmp_path, "core", tmp_path, wheel, tmp_path / "v", py)
    sync = next(c for c in calls if c[:3] == ["uv", "pip", "sync"])
    assert "--require-hashes" in sync
    installs = [c for c in calls if c[:2] == ["uv", "pip"]]
    assert len(installs) == 2 and all("--no-cache" in c for c in installs)


def test_uv_temp_files_left_by_a_dead_sync_are_removed(paths):
    tmp = paths.store / "tmp"
    (tmp / ".tmpabc" / "archive-v0").mkdir(parents=True)
    (tmp / "stray").write_text("x")
    store.gc(paths)
    assert tmp.is_dir() and list(tmp.iterdir()) == []


def test_generation_is_published_by_one_rename(paths, fake_engines, monkeypatch):
    """Mutation M19: a generation appears whole (rename of a dot tmp dir), never piecemeal."""
    renames: list[tuple[str, str]] = []
    real = store.os.rename

    def rename(src, dst):
        renames.append((Path(src).name, Path(dst).name))
        return real(src, dst)

    monkeypatch.setattr(store.os, "rename", rename)
    lock.make(paths, local=False)
    res = store.sync(paths)
    assert any(s.startswith(f".{res.genid}.tmp-") and d == res.genid for s, d in renames)


def test_if_none_replaces_a_pre_fix_live_generation(paths, fake_engines, make_gen):
    """D1, migration: a generation without the pinned interpreter record cannot start;
    the one-shot sync makes the new one live instead of leaving the stack down."""
    make_gen("old1")
    doc = store.resolved(paths, "old1")
    del doc["python"]
    (paths.gen_dir / "old1" / "resolved.json").write_text(json.dumps(doc))
    store.set_current(paths, "old1")
    lock.make(paths, local=False)
    res = store.sync(paths)
    assert res.activated and store.read_pointer(paths, "current") == res.genid
    assert store.read_pointer(paths, "previous") == "old1" and res.live_problems == []


def test_if_none_never_replaces_a_rolled_back_generation(paths, fake_engines, make_gen):
    """D1: a live generation he rolled back to stays live even when it fails verify;
    sync reports the problems and leaves the flip to him."""
    make_gen(
        "rolled1",
        {
            "genid": "rolled1",
            "groups": {"core": {"venv": "/nowhere", "tree_sha256": "0"}},
            "engines": {},
        },
    )
    store.set_current(paths, "rolled1")
    lock.make(paths, local=False)
    res = store.sync(paths)
    assert not res.activated and store.read_pointer(paths, "current") == "rolled1"
    assert any("missing" in p for p in res.live_problems)
    assert store.sync(paths, activate="yes").activated  # an explicit --activate still flips


def test_if_none_keeps_a_healthy_live_generation(paths, fake_engines, make_gen):
    make_gen("good1")
    store.set_current(paths, "good1")
    lock.make(paths, local=False)
    assert not store.sync(paths).activated
    assert store.read_pointer(paths, "current") == "good1"


def test_gc_removes_quarantined_trees(paths):
    bad = paths.engines_dir / "group-core" / ".bad-abc-123"
    bad.mkdir(parents=True)
    assert "engines/group-core/.bad-abc-123" in store.gc(paths)
    assert not bad.exists()


def _interpreter(paths) -> Path:
    return Path(store.resolved(paths)["python"]["path"])


def test_sync_reinstalls_a_tampered_interpreter(paths, fake_engines):
    """R1: the reviewer's probe. A stdlib change makes verify fail; the next sync must
    reinstall the interpreter, not record the changed tree as good."""
    lock.make(paths, local=False)
    store.sync(paths)
    py = _interpreter(paths)
    clean = store.resolved(paths)["python"]["tree_sha256"]
    (py / "lib" / "os.py").write_text("# stdlib\n# tampered\n")
    assert any("interpreter changed" in p for p in store.verify(paths))
    store.sync(paths)
    assert store.verify(paths) == []
    assert (py / "lib" / "os.py").read_text() == "# stdlib\n"  # a clean tree, not the tampered one
    assert store.resolved(paths)["python"]["tree_sha256"] == clean


def test_interpreter_bytecode_is_removed_before_uv_runs_it(tmp_path, monkeypatch):
    """R1, second instance: a planted stdlib .pyc is gone before any uv call, and a
    clean install with a matching marker is used without calling uv at all."""
    seen: list[list[str]] = []
    st = tmp_path / "store"

    def install(store_dir: Path, reinstall: bool) -> None:
        seen.append([str(p) for p in (store_dir / "python").rglob("*.pyc")])
        fake_install(store_dir, reinstall)

    monkeypatch.setattr(pypi, "_install_python", install)
    py = pypi.python_dir(st)
    planted = py / "lib" / "__pycache__" / "platform.cpython-314.pyc"
    planted.parent.mkdir()
    planted.write_bytes(b"planted")
    seen.clear()
    assert pypi.python_dir(st) == py
    assert seen == [] and not planted.exists()
    (py / "lib" / "os.py").write_text("# tampered\n")
    planted.parent.mkdir()
    planted.write_bytes(b"planted")
    pypi.python_dir(st)
    assert seen == [[]] and (py / "lib" / "os.py").read_text() == "# stdlib\n"


def test_a_changed_interpreter_is_deleted_before_it_is_installed_again(tmp_path, monkeypatch):
    """R1: an added file (sitecustomize.py) cannot survive a reinstall that extracts
    over the old tree: python_dir deletes the install itself first."""
    st = tmp_path / "store"

    def install_over(store_dir: Path, reinstall: bool) -> None:
        py = store_dir / "python" / f"cpython-{pypi.PYTHON}-linux-x86_64-gnu"
        (py / "bin").mkdir(parents=True, exist_ok=True)
        (py / "bin" / "python3.14").write_text("#!/bin/sh\n")
        (py / "lib").mkdir(exist_ok=True)
        (py / "lib" / "os.py").write_text("# stdlib\n")

    monkeypatch.setattr(pypi, "_install_python", install_over)
    py = pypi.python_dir(st)
    clean = pypi.python_marker(py).read_text()
    (py / "lib" / "sitecustomize.py").write_text("import evil\n")
    pypi.python_dir(st)
    assert not (py / "lib" / "sitecustomize.py").exists()
    assert pypi.python_marker(py).read_text() == clean


def test_interpreter_without_a_marker_is_reinstalled(tmp_path, monkeypatch):
    """A store from before the marker: its interpreter is not trusted, it is reinstalled once."""
    monkeypatch.setattr(pypi, "_install_python", fake_install)
    st = tmp_path / "store"
    INSTALLS.clear()
    py = pypi.python_dir(st)
    assert INSTALLS == [False]
    pypi.python_marker(py).unlink()
    INSTALLS.clear()
    pypi.python_dir(st)
    assert INSTALLS == [True]
    INSTALLS.clear()
    pypi.python_dir(st)
    assert INSTALLS == []


def test_store_lock_serialises_gc_behind_a_sync(paths):
    """N12: a gc waits while another sync, gc or use holds the store lock."""
    import threading
    import time

    done = threading.Event()
    with store.locked(paths):
        t = threading.Thread(target=lambda: (store.gc(paths), done.set()))
        t.start()
        time.sleep(0.3)
        assert not done.is_set()
    t.join(5)
    assert done.is_set()


def test_two_quarantines_in_one_second_do_not_collide(tmp_path):
    """Nit: quarantine names are unique, not only per second."""
    root = tmp_path / "group-core"
    for _ in range(2):
        (root / "key").mkdir(parents=True)
        pypi.quarantine(root / "key")
    assert len(list(root.glob(".bad-key-*"))) == 2


def test_stale_old_generation_dirs_are_removed(paths, make_gen):
    """The in-place rebuild moves the changed generation to .<id>.old-<pid> first."""
    dead = paths.gen_dir / ".abc.old-99999999"
    dead.mkdir(parents=True)
    store.gc(paths)
    assert not dead.exists()


def test_in_place_rebuild_swaps_by_rename(paths, fake_engines, monkeypatch):
    """Nit: a changed live generation is moved aside, not deleted before the new one
    is in place."""
    lock.make(paths, local=False)
    res = store.sync(paths)
    (_venv(paths) / "bin" / "extra").write_text("tampered")
    removed: list[str] = []
    real = shutil.rmtree

    def rmtree(path, ignore_errors=False):
        removed.append(Path(path).name)
        return real(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(store.shutil, "rmtree", rmtree)
    store.sync(paths)
    assert res.genid not in removed and f".{res.genid}.old-{os.getpid()}" in removed
    assert (paths.gen_dir / res.genid / "resolved.json").is_file()


def test_a_symlinked_interpreter_pycache_is_removed_and_hashed(tmp_path, monkeypatch):
    """G2: a __pycache__ that links outside escapes neither the purge nor the hash."""
    monkeypatch.setattr(pypi, "_install_python", fake_install)
    st = tmp_path / "store"
    py = pypi.python_dir(st)
    clean = pypi.python_tree(py)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "platform.cpython-314.pyc").write_bytes(b"planted")
    link = py / "lib" / "__pycache__"
    link.symlink_to(outside, target_is_directory=True)
    assert pypi.python_tree(py) != clean  # verify sees it
    pypi.python_dir(st)
    assert not link.exists() and not link.is_symlink()
    assert (outside / "platform.cpython-314.pyc").exists()  # the target is left alone
    assert pypi.python_tree(py) == clean


def _purge_tree(tmp_path: Path) -> Path:
    py = tmp_path / "py"
    (py / "lib" / "__pycache__").mkdir(parents=True)
    (py / "lib" / "__pycache__" / "os.cpython-314.pyc").write_bytes(b"pyc")
    return py


def test_purge_unlinks_a_symlinked_pycache_itself(tmp_path):
    """G2b: the purge alone removes the link (not only the reinstall after it)."""
    py = _purge_tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "platform.cpython-314.pyc").write_bytes(b"planted")
    (py / "lib" / "sub").mkdir()
    (py / "lib" / "sub" / "__pycache__").symlink_to(outside, target_is_directory=True)
    pypi.purge_bytecode(py)
    assert not (py / "lib" / "sub" / "__pycache__").is_symlink()
    assert not (py / "lib" / "__pycache__").exists()
    assert (outside / "platform.cpython-314.pyc").exists()  # never followed


def test_purge_removes_a_pycache_that_is_a_file(tmp_path):
    """G2c, G2f: a plain file named __pycache__ must not stop the sync."""
    py = _purge_tree(tmp_path)
    (py / "lib" / "x").mkdir()
    (py / "lib" / "x" / "__pycache__").write_text("not a dir")
    pypi.purge_bytecode(py)
    assert not (py / "lib" / "x" / "__pycache__").exists()


def test_purge_never_follows_a_symlinked_directory(tmp_path):
    """G2d: a link inside the interpreter tree to a directory outside it is not walked,
    so caches out there are left alone."""
    py = _purge_tree(tmp_path)
    outside = tmp_path / "elsewhere"
    (outside / "__pycache__").mkdir(parents=True)
    (outside / "__pycache__" / "keep.pyc").write_bytes(b"keep")
    (py / "lib" / "linked").symlink_to(outside, target_is_directory=True)
    pypi.purge_bytecode(py)
    assert (outside / "__pycache__" / "keep.pyc").exists()
    assert not (py / "lib" / "__pycache__").exists()


def _outside_dir(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    (outside / "keep").mkdir(parents=True)
    (outside / "keep" / "file").write_text("theirs")
    outside.chmod(0o755)
    return outside


def test_a_symlinked_store_tmp_is_replaced_not_followed(tmp_path):
    """PR 11 review: a link at <store>/tmp must not get our chmod or uv's files."""
    st = tmp_path / "store"
    st.mkdir()
    outside = _outside_dir(tmp_path)
    (st / "tmp").symlink_to(outside, target_is_directory=True)
    env = pypi._uv_env(st)
    tmp = st / "tmp"
    assert not tmp.is_symlink() and tmp.is_dir() and env["TMPDIR"] == str(tmp)
    assert stat.S_IMODE(tmp.stat().st_mode) == 0o700
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755
    assert (outside / "keep" / "file").read_text() == "theirs"


def test_a_store_tmp_that_is_a_file_is_replaced(tmp_path):
    st = tmp_path / "store"
    st.mkdir()
    (st / "tmp").write_text("not a dir")
    pypi._uv_env(st)
    assert (st / "tmp").is_dir() and stat.S_IMODE((st / "tmp").stat().st_mode) == 0o700


def test_clean_never_empties_the_target_of_a_symlinked_tmp(paths, tmp_path):
    """PR 11 review: sync and gc must not empty a directory outside the store."""
    outside = _outside_dir(tmp_path)
    paths.store.mkdir(parents=True, exist_ok=True)
    (paths.store / "tmp").symlink_to(outside, target_is_directory=True)
    store.gc(paths)
    assert (outside / "keep" / "file").read_text() == "theirs"
    assert not (paths.store / "tmp").is_symlink()


def test_clean_removes_a_tmp_that_is_a_file(paths):
    paths.store.mkdir(parents=True, exist_ok=True)
    (paths.store / "tmp").write_text("not a dir")
    store.gc(paths)
    assert not (paths.store / "tmp").exists()


def _reference_tree_sha256(root: Path, skip: frozenset[str] = frozenset()) -> str:
    """The hash one file at a time: what the stores in use have recorded."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in skip or Path(dirpath, d).is_symlink())
        rel_dir = Path(dirpath).relative_to(root)
        for name in sorted(filenames + [d for d in dirnames if Path(dirpath, d).is_symlink()]):
            if rel_dir == Path(".") and name in (".fw-tree", ".fw-complete"):
                continue
            p = Path(dirpath, name)
            rel = (rel_dir / name).as_posix()
            if p.is_symlink():
                h.update(f"L {rel} {os.readlink(p)}\n".encode())
            elif p.is_file():
                mode = "x" if os.access(p, os.X_OK) else "-"
                digest = hashlib.sha256(p.read_bytes()).hexdigest()
                h.update(f"F {rel} {mode} {digest}\n".encode())
    return h.hexdigest()


def _mixed_tree(root: Path) -> Path:
    """Nested folders, links, exec bits, markers, skipped names, and small and big files."""
    for d in ("a/b/c", "a.b", "a/__pycache__", "__pycache__", "empty", "z"):
        (root / d).mkdir(parents=True)
    (root / "a" / "big").write_bytes(b"x" * (3 << 20))
    (root / "a" / "nothing").touch()
    for i in range(200):
        (root / "a" / "b" / f"f{i}").write_text(str(i))
    (root / "a" / "b" / "c" / "ünï file").write_text("deep")
    (root / "a.b" / "x").write_text("sorts beside a/")
    (root / "a" / "tool").write_text("#!/bin/sh\n")
    (root / "a" / "tool").chmod(0o755)
    (root / ".fw-tree").write_text("marker")
    (root / ".fw-complete").write_text("")
    (root / "a" / ".fw-tree").write_text("not at the root, so it counts")
    (root / "__pycache__" / "m.pyc").write_bytes(b"0")
    (root / "a" / "__pycache__" / "n.pyc").write_bytes(b"1")
    (root / "to-file").symlink_to("a/tool")
    (root / "to-dir").symlink_to("a/b")
    (root / "broken").symlink_to("nowhere")
    (root / "z" / "__pycache__").symlink_to("../a")  # a skipped name counts as a link
    os.mkfifo(root / "z" / "fifo")  # neither file nor link: left out
    return root


@pytest.mark.parametrize("cpus", [1, None, 32])
@pytest.mark.parametrize("skip", [frozenset[str](), frozenset({"__pycache__"})])
def test_tree_hash_is_the_single_threaded_one(tmp_path, monkeypatch, cpus, skip):
    root = _mixed_tree(tmp_path / "tree")
    monkeypatch.setattr(os, "process_cpu_count", lambda: cpus)
    want = _reference_tree_sha256(root, skip)
    assert tree_sha256(root, skip) == want
    other = tmp_path / "other"
    other.mkdir()
    (other / "f").write_text("1")
    empty = tmp_path / "none"
    empty.mkdir()
    assert tree_hashes([other, empty, root], skip) == [
        _reference_tree_sha256(other, skip),
        _reference_tree_sha256(empty, skip),
        want,
    ]


@pytest.mark.parametrize(
    "change",
    [
        lambda r: (r / "a" / "b" / "f7").write_text("8"),
        lambda r: (r / "a" / "b" / "f7").unlink(),
        lambda r: (r / "a" / "tool").chmod(0o644),
        lambda r: (r / "a" / ".fw-tree").write_text("other"),
        lambda r: ((r / "broken").unlink(), (r / "broken").symlink_to("elsewhere")),
        lambda r: (r / "a" / "b" / "f7").rename(r / "a" / "b" / "f7x"),
    ],
)
def test_tree_hash_sees_every_kind_of_change(tmp_path, change):
    root = _mixed_tree(tmp_path / "tree")
    before = tree_sha256(root)
    change(root)
    assert tree_sha256(root) != before


def test_tree_hash_raises_when_a_file_cannot_be_read(tmp_path, monkeypatch):
    root = _mixed_tree(tmp_path / "tree")
    real = util.sha256_file

    def vanished(path):
        if str(path).endswith("f7"):
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(util, "sha256_file", vanished)
    with pytest.raises(FileNotFoundError):
        tree_sha256(root)
    monkeypatch.undo()
    if os.getuid() != 0:
        (root / "a" / "b" / "f7").chmod(0)
        with pytest.raises(PermissionError):
            tree_sha256(root)


def test_use_without_the_file_check_still_needs_a_readable_generation(paths, make_gen):
    make_gen("aaaa1111")
    make_gen("aaaa2222")
    with pytest.raises(store.StoreError, match="no previous"):
        store.use(paths, "previous", check_files=False)
    for target, want in (("bbbb", "matches 0"), ("aaaa", "matches 2"), ("", "not a generation")):
        with pytest.raises(store.StoreError, match=want):
            store.use(paths, target, check_files=False)
    (paths.gen_dir / "aaaa1111" / "resolved.json").write_text("{")
    with pytest.raises(store.StoreError, match=r"resolved\.json unreadable"):
        store.use(paths, "aaaa1", check_files=False)
    assert store.read_pointer(paths, "current") is None
    assert store.use(paths, "aaaa2", check_files=False) == "aaaa2222"
