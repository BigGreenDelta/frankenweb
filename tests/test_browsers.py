# ruff: noqa: F811 - fake_engines is a fixture imported from test_store
"""Browser kinds: config, lock, sync into the store, verify, gc and the run-time env.

The installers are faked: each lays down revision folders the way Playwright's
does (plus its .links records). No browser is downloaded or launched here; the
image workflow and scripts/host-check.sh launch them in the container.
"""

import json
import os
from pathlib import Path

import pytest
from test_store import fake_engines  # noqa: F401 - fixture

from frankenweb import config, lock, store
from frankenweb.config import ConfigError
from frankenweb.kinds import browsers
from frankenweb.paths import Paths
from frankenweb.util import tree_sha256

BROWSERS_TOML = """
[browsers.pw]
kind = "playwright"
follows = "playwright"
install = ["chromium", "--only-shell"]
licence = "BSD-3-Clause"
update = "strict"

[browsers.pr]
kind = "patchright"
follows = "patchright"
install = ["chromium"]
licence = "BSD-3-Clause"
update = "strict"
"""

UV_LOCK_EXTRA = (
    '\n[[package]]\nname = "playwright"\nversion = "1.66.0"\n'
    '\n[[package]]\nname = "patchright"\nversion = "1.64.4"\n'
)

# What each fake installer lays down: folder -> file contents.
BUILDS = {
    ("playwright", "1.66.0"): {"chromium_headless_shell-1259": "shell 1259", "ffmpeg-1013": "ff"},
    ("patchright", "1.64.4"): {
        "chromium-1248": "chrome 1248",
        "chromium_headless_shell-1248": "shell 1248",
        "ffmpeg-1013": "ff",
    },
}


@pytest.fixture
def bpaths(paths):
    (paths.defaults / "engines.toml").write_text(
        (paths.defaults / "engines.toml").read_text() + BROWSERS_TOML
    )
    (paths.defaults / "uv.lock").write_text(
        (paths.defaults / "uv.lock").read_text() + UV_LOCK_EXTRA
    )
    return paths


@pytest.fixture
def fake_installer(monkeypatch):
    """Replaces the real `<python> -m playwright install`; records each call."""
    calls: list[tuple[str, str, Path, Path | None]] = []
    versions = {"playwright": "1.66.0", "patchright": "1.64.4"}

    def install(python, spec, registry, tmpdir):
        version = versions[spec.kind]
        calls.append((spec.id, " ".join(python), registry, tmpdir))
        for folder, body in BUILDS[(spec.kind, version)].items():
            d = registry / folder
            if (d / "INSTALLATION_COMPLETE").exists():
                continue
            (d / "bin").mkdir(parents=True)
            (d / "bin" / "chrome").write_text(body)
            (d / "bin" / "chrome").chmod(0o755)
            (d / "INSTALLATION_COMPLETE").write_text("")
        (registry / ".links").mkdir(exist_ok=True)
        (registry / ".links" / "abc").write_text(str(python))

    def lock_python(core_project, pkg, workdir):
        lock_pythons.append((pkg, workdir))
        return ["lock-python", pkg]

    lock_pythons: list[tuple[str, Path]] = []
    monkeypatch.setattr(browsers, "install", install)
    monkeypatch.setattr(browsers, "lock_python", lock_python)
    return {"calls": calls, "versions": versions, "lock_pythons": lock_pythons}


def _lock(bpaths, fake_engines, fake_installer):
    return lock.make(bpaths, local=False)


# --- config -------------------------------------------------------------------------


def _cfg(bpaths, table: str) -> config.Config:
    (bpaths.defaults / "engines.toml").write_text(
        (bpaths.defaults / "engines.toml").read_text() + table
    )
    return config.load(bpaths, use_local=False)


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ('follows = "playwright"\ninstall = ["chromium"]\nupdate = "strict"\n', "no licence"),
        (
            'follows = "patchright"\ninstall = ["chromium"]\nlicence = "MIT"\nupdate = "strict"\n',
            "follows must be 'playwright'",
        ),
        (
            'follows = "playwright"\ninstall = ["chromium", "--with-deps"]\nlicence = "MIT"\n'
            'update = "strict"\n',
            "install may hold only",
        ),
        (
            'follows = "playwright"\ninstall = ["--only-shell"]\nlicence = "MIT"\n'
            'update = "strict"\n',
            "names no browser",
        ),
        ('follows = "playwright"\ninstall = []\nlicence = "MIT"\nupdate = "strict"\n', "non-empty"),
        (
            'follows = "playwright"\ninstall = ["chromium"]\nlicence = "MIT"\nupdate = "patch"\n',
            'update = \\"strict\\"',
        ),
        (
            'follows = "playwright"\ninstall = ["chromium"]\nlicence = "MIT"\nupdate = "strict"\n'
            'version = "1"\n',
            "unknown key 'version'",
        ),
        (
            'follows = "playwright"\ninstall = "chromium"\nlicence = "MIT"\nupdate = "strict"\n',
            "install must be a list",
        ),
    ],
)
def test_browser_config_is_strict(bpaths, table, message):
    with pytest.raises(ConfigError) as err:
        _cfg(bpaths, f'\n[browsers.x]\nkind = "playwright"\n{table}')
    assert message.replace('\\"', '"') in str(err.value)


def test_a_browser_kind_belongs_in_browsers(bpaths):
    with pytest.raises(ConfigError, match="belongs in \\[browsers\\]"):
        _cfg(
            bpaths,
            '\n[engines.x]\nkind = "playwright"\nfollows = "playwright"\ninstall = ["chromium"]\n'
            'licence = "MIT"\nupdate = "strict"\ncost = "free"\n',
        )


def test_the_repo_config_declares_both_browsers():
    root = Path(__file__).parent.parent

    p = Paths(root, root / "no-local", root / "s", root / "c", root / "d", root / "r")
    cfg = config.load(p, use_local=False)
    kinds = {s.id: s.kind for s in cfg.specs() if s.section == "browsers"}
    assert kinds == {"playwright-chromium": "playwright", "patchright-chromium": "patchright"}


# --- lock ---------------------------------------------------------------------------


def test_lock_records_follows_revisions_and_hashes(bpaths, fake_engines, fake_installer):
    lk = lock.read(_lock(bpaths, fake_engines, fake_installer), False)
    pw = lk.data["browsers"]["pw"]
    assert pw["follows"] == "playwright==1.66.0"
    assert pw["install"] == ["chromium", "--only-shell"]
    assert set(pw["revisions"]) == {"chromium_headless_shell-1259", "ffmpeg-1013"}
    pr = lk.data["browsers"]["pr"]
    assert pr["follows"] == "patchright==1.64.4"
    assert pr["revisions"]["ffmpeg-1013"] == pw["revisions"]["ffmpeg-1013"]
    # Each installs with its package from the core group's hashed requirements
    # (lock_python), into a throwaway dir under <store>/tmp that is gone, with the
    # installer's temporary files there too.
    store_tmp = bpaths.store / "tmp"
    assert sorted(c[:2] for c in fake_installer["calls"]) == [
        ("pr", "lock-python patchright"),
        ("pw", "lock-python playwright"),
    ]
    assert all(c[2].parent == store_tmp and c[3] == store_tmp for c in fake_installer["calls"])
    assert sorted(fake_installer["lock_pythons"]) == [
        ("patchright", store_tmp),
        ("playwright", store_tmp),
    ]
    assert not any(c[2].exists() for c in fake_installer["calls"])


def test_relock_reuses_unchanged_entries_without_a_download(bpaths, fake_engines, fake_installer):
    first = lock.read(_lock(bpaths, fake_engines, fake_installer), False).data["browsers"]
    n = len(fake_installer["calls"])
    again = lock.read(_lock(bpaths, fake_engines, fake_installer), False).data["browsers"]
    assert len(fake_installer["calls"]) == n
    assert again == first
    # A new install argument re-installs that one entry.
    toml = bpaths.defaults / "engines.toml"
    toml.write_text(
        toml.read_text().replace(
            'install = ["chromium"]\n', 'install = ["chromium", "--no-shell"]\n'
        )
    )
    lock.make(bpaths, local=False)
    assert [c[0] for c in fake_installer["calls"][n:]] == ["pr"]


def test_a_browser_package_missing_from_uv_lock_is_an_error(bpaths, fake_engines, fake_installer):
    (bpaths.defaults / "uv.lock").write_text(
        (bpaths.defaults / "uv.lock").read_text().replace('name = "patchright"', 'name = "other"')
    )
    with pytest.raises(browsers.BrowserError, match="patchright is not in the core group"):
        lock.make(bpaths, local=False)


def test_two_entries_must_agree_on_a_shared_folder():
    with pytest.raises(browsers.BrowserError, match="different contents"):
        browsers.check_shared(
            {
                "a": {"revisions": {"ffmpeg-1013": "1" * 64}},
                "b": {"revisions": {"ffmpeg-1013": "2" * 64}},
            }
        )


# --- sync, verify, gc -----------------------------------------------------------------


def _synced(bpaths, fake_engines, fake_installer):
    _lock(bpaths, fake_engines, fake_installer)
    res = store.sync(bpaths)
    return res, store.resolved(bpaths, res.genid)


def test_sync_installs_every_browser_into_one_registry(bpaths, fake_engines, fake_installer):
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    b = doc["browsers"]
    reg = Path(b["path"])
    assert reg.parent == bpaths.store / "browsers" and reg.name == b["key"]
    assert sorted(p.name for p in reg.iterdir()) == [
        "chromium-1248",
        "chromium_headless_shell-1248",
        "chromium_headless_shell-1259",
        "ffmpeg-1013",
    ]  # .links is gone; ffmpeg once
    # The generation's own core venv ran the installers, writing no bytecode.
    venv_python = str(Path(doc["groups"]["core"]["venv"]) / "bin" / "python")
    sync_calls = [c for c in fake_installer["calls"] if c[1].startswith(venv_python)]
    assert {c[0] for c in sync_calls} == {"pw", "pr"}
    assert all(c[1] == f"{venv_python} -I -B" for c in sync_calls)
    assert store.verify(bpaths, res.genid) == []
    assert doc["browsers"]["entries"]["pw"]["follows"] == "playwright==1.66.0"


def test_a_second_sync_reuses_the_registry(bpaths, fake_engines, fake_installer):
    _synced(bpaths, fake_engines, fake_installer)
    n = len(fake_installer["calls"])
    (bpaths.store / "current").unlink()
    store.sync(bpaths)
    assert len(fake_installer["calls"]) == n


def test_verify_catches_a_changed_browser(bpaths, fake_engines, fake_installer):
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    chrome = Path(doc["browsers"]["path"]) / "chromium-1248" / "bin" / "chrome"
    chrome.write_text("patched")
    assert store.verify(bpaths, res.genid) == ["browsers: chromium-1248 changed since sync"]


@pytest.mark.parametrize("what", ["folder", "links", "marker"])
def test_verify_catches_extra_entries(bpaths, fake_engines, fake_installer, what):
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    reg = Path(doc["browsers"]["path"])
    if what == "folder":
        (reg / "chromium-9999").mkdir()
        want = "unexpected chromium-9999"
    elif what == "links":
        (reg / ".links").mkdir()
        want = "unexpected .links"
    else:
        # Host validation at launch would write this: run time turns it off, and the
        # store is not the browser's to write.
        (reg / "chromium-1248" / "DEPENDENCIES_VALIDATED").write_text("")
        want = "chromium-1248 changed since sync"
    assert any(want in p for p in store.verify(bpaths, res.genid))


def test_a_symlinked_folder_is_refused_not_followed(bpaths, fake_engines, fake_installer, tmp_path):
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    reg = Path(doc["browsers"]["path"])
    outside = tmp_path / "outside"
    (reg / "ffmpeg-1013").rename(outside)
    (reg / "ffmpeg-1013").symlink_to(outside)
    assert any("not a plain directory" in p for p in store.verify(bpaths, res.genid))


def test_sync_rebuilds_a_changed_registry_and_keeps_the_old_aside(
    bpaths, fake_engines, fake_installer
):
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    reg = Path(doc["browsers"]["path"])
    (reg / "chromium-1248" / "bin" / "chrome").write_text("patched")
    res2 = store.sync(bpaths)
    assert res2.genid == res.genid and res2.created
    assert store.verify(bpaths, res.genid) == []
    assert any(p.name.startswith(f".bad-{reg.name}-") for p in reg.parent.iterdir())


@pytest.mark.usefixtures("fake_engines")
def test_stage_refuses_registry_repair(bpaths: Paths, fake_installer: dict) -> None:
    lock.make(bpaths, local=False)
    live = store.sync(bpaths).genid
    # Damage only the candidate registry so verification of the live one succeeds.
    (bpaths.local / "engines.local.toml").write_text("[browsers.pr]\nenabled = false\n")
    lock.make(bpaths, local=True)
    candidate = store.sync(bpaths, activate="no").genid
    registry = Path(store.resolved(bpaths, candidate)["browsers"]["path"])
    extra = registry / "unexpected"
    extra.mkdir()
    assert not store.verify(bpaths, live) and store.verify(bpaths, candidate)
    fake_installer["calls"].clear()

    with pytest.raises(store.StoreError, match="browser registry needs maintenance"):
        store.sync(bpaths, activate="no", stage_live=live)
    assert extra.is_dir() and not fake_installer["calls"]
    assert store.read_pointer(bpaths, "current") == live


def test_a_download_that_differs_from_the_lock_is_refused(bpaths, fake_engines, fake_installer):
    _lock(bpaths, fake_engines, fake_installer)
    BUILDS[("patchright", "1.64.4")]["chromium-1248"] = "something else"
    try:
        with pytest.raises(browsers.BrowserError, match="do not match the lock"):
            store.sync(bpaths)
    finally:
        BUILDS[("patchright", "1.64.4")]["chromium-1248"] = "chrome 1248"
    root = bpaths.store / "browsers"
    assert not [p for p in root.iterdir() if not p.name.startswith(".bad-")]


def test_sync_refuses_a_lock_that_follows_another_version(bpaths, fake_engines, fake_installer):
    _lock(bpaths, fake_engines, fake_installer)
    (bpaths.defaults / "uv.lock").write_text(
        (bpaths.defaults / "uv.lock").read_text().replace('"1.66.0"', '"1.67.0"')
    )
    # The uv.lock hash changed too, so the native lock check refuses first; either way
    # a stale browser pin never syncs.
    with pytest.raises(store.StoreError, match="relock"):
        store.sync(bpaths)


def test_browser_lock_check_names_the_follows_mismatch(bpaths, fake_engines, fake_installer):
    path = _lock(bpaths, fake_engines, fake_installer)
    text = path.read_text().replace(
        'follows = "playwright==1.66.0"', 'follows = "playwright==1.65.0"'
    )
    path.write_text(text)
    cfg, lk = lock.choose(bpaths)
    with pytest.raises(store.StoreError, match="follows playwright==1.65.0"):
        store._check_native_locks(bpaths, cfg, lk)


def test_gc_drops_registries_no_kept_generation_names(bpaths, fake_engines, fake_installer):
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    root = bpaths.store / "browsers"
    stale = root / "0123456789abcdef"
    (stale / "chromium-1").mkdir(parents=True)
    bad = root / ".bad-x-1"
    bad.mkdir()
    dead_tmp = root / ".abc.tmp-999999999"
    dead_tmp.mkdir()
    dropped = store.gc(bpaths, keep=1)
    assert not stale.exists() and not bad.exists() and not dead_tmp.exists()
    assert Path(doc["browsers"]["path"]).is_dir()
    assert any("0123456789abcdef" in d for d in dropped)


def test_an_unlocked_browser_stops_the_sync(bpaths, fake_engines, fake_installer):
    path = _lock(bpaths, fake_engines, fake_installer)
    data = path.read_text()
    path.write_text(data[: data.index("[browsers.pr]")])
    with pytest.raises(store.StoreError, match="pr is enabled but not in"):
        store.sync(bpaths)


# --- run time -----------------------------------------------------------------------


def test_prepare_environ_points_at_the_generation(
    bpaths, fake_engines, fake_installer, monkeypatch
):
    _res, doc = _synced(bpaths, fake_engines, fake_installer)
    monkeypatch.setattr(browsers.os, "geteuid", lambda: 1000)
    monkeypatch.setattr("frankenweb.secrets.browser_gate", lambda env: None)
    env: dict[str, str] = {}
    assert browsers.prepare_environ(doc, env) is None
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == doc["browsers"]["path"]
    assert env["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] == "1"
    assert env["PLAYWRIGHT_SKIP_BROWSER_GC"] == "1"
    assert env["PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS"] == "1"
    assert "PLAYWRIGHT_NODEJS_PATH" not in env  # not root: the bundled node


def test_as_root_the_driver_goes_through_browser_node(
    bpaths, fake_engines, fake_installer, monkeypatch, tmp_path
):
    _res, doc = _synced(bpaths, fake_engines, fake_installer)
    wrapper = tmp_path / "browser-node"
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    monkeypatch.setattr(browsers, "NODE_WRAPPER", wrapper)
    monkeypatch.setattr(browsers.os, "geteuid", lambda: 0)
    monkeypatch.setattr("frankenweb.secrets.browser_gate", lambda env: None)
    env: dict[str, str] = {}
    assert browsers.prepare_environ(doc, env) is None
    assert env["PLAYWRIGHT_NODEJS_PATH"] == str(wrapper)
    wrapper.unlink()  # no wrapper: browsers would run as root, so they stay off
    env = {}
    assert "would run as root" in (browsers.prepare_environ(doc, env) or "")
    assert env["PLAYWRIGHT_NODEJS_PATH"] == browsers.REFUSED_NODE


def test_the_gate_turns_every_driver_off(bpaths, fake_engines, fake_installer, monkeypatch):
    _res, doc = _synced(bpaths, fake_engines, fake_installer)
    monkeypatch.setattr(browsers.os, "geteuid", lambda: 1000)
    monkeypatch.setattr("frankenweb.secrets.browser_gate", lambda env: "browsers stay off: x")
    env: dict[str, str] = {"PLAYWRIGHT_NODEJS_PATH": "/usr/bin/node"}
    assert browsers.prepare_environ(doc, env) == "browsers stay off: x"
    assert env["PLAYWRIGHT_NODEJS_PATH"] == browsers.REFUSED_NODE
    assert not os.path.exists(browsers.REFUSED_NODE)


def test_a_generation_without_browsers_turns_drivers_off(monkeypatch):
    monkeypatch.setattr("frankenweb.secrets.browser_gate", lambda env: None)
    env: dict[str, str] = {}
    assert browsers.prepare_environ({"groups": {}}, env) == "no browsers in this generation"
    assert env["PLAYWRIGHT_NODEJS_PATH"] == browsers.REFUSED_NODE


def test_resolved_json_carries_each_engines_cost(bpaths, fake_engines, fake_installer):
    _res, doc = _synced(bpaths, fake_engines, fake_installer)
    assert doc["engines"]["http"]["cost"] == "free"
    assert "pw" not in doc["engines"]
    assert json.dumps(doc)  # plain JSON


def test_folder_hashes_match_util_tree_hash(tmp_path):
    (tmp_path / "chromium-1" / "x").mkdir(parents=True)
    (tmp_path / "chromium-1" / "x" / "f").write_text("1")
    assert browsers.folder_hashes(tmp_path) == {"chromium-1": tree_sha256(tmp_path / "chromium-1")}


def test_browser_lock_check_names_other_install_arguments(bpaths, fake_engines, fake_installer):
    path = _lock(bpaths, fake_engines, fake_installer)
    path.write_text(
        path.read_text().replace('install = ["chromium"]', 'install = ["chromium", "--no-shell"]')
    )
    cfg, lk = lock.choose(bpaths)
    with pytest.raises(store.StoreError, match="other install arguments"):
        store._check_native_locks(bpaths, cfg, lk)


# --- links under the store (review F1) and other store spellings (F4) -----------------


def _outside(tmp_path: Path) -> Path:
    """A directory that is not the store's: a shared Playwright cache, another disk."""
    out = tmp_path / "outside"
    (out / "chromium-1111" / "bin").mkdir(parents=True)
    (out / "chromium-1111" / "bin" / "chrome").write_text("someone else's browser")
    (out / "victim.txt").write_text("keep me")
    (out / ".old.tmp-999999999").mkdir()
    return out


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): (p.read_text() if p.is_file() else "dir")
        for p in sorted(root.rglob("*"))
    }


@pytest.mark.parametrize("what", ["symlink", "file"])
def test_sync_refuses_a_browsers_dir_that_is_not_a_plain_directory(
    bpaths, fake_engines, fake_installer, tmp_path, what
):
    _lock(bpaths, fake_engines, fake_installer)
    out = _outside(tmp_path)
    before = _snapshot(out)
    broot = bpaths.store / "browsers"
    bpaths.store.mkdir(parents=True, exist_ok=True)
    if what == "symlink":
        broot.symlink_to(out, target_is_directory=True)
    else:
        broot.write_text("not a directory")
    with pytest.raises(store.StoreError, match="browsers is (a symlink|not a directory)"):
        store.sync(bpaths)
    with pytest.raises(store.StoreError, match="browsers is"):
        store.gc(bpaths, keep=0)
    assert _snapshot(out) == before
    assert not [c for c in fake_installer["calls"] if c[2].parent == out]


def test_a_browsers_dir_linked_after_sync_is_never_walked(
    bpaths, fake_engines, fake_installer, tmp_path
):
    """Linked later (moved to a bigger disk): gc refuses and touches nothing, verify
    reports it, and the outside files stay byte for byte."""
    res, _doc = _synced(bpaths, fake_engines, fake_installer)
    out = _outside(tmp_path)
    broot = bpaths.store / "browsers"
    for reg in broot.iterdir():
        reg.rename(out / reg.name)  # the operator moved the registry with the link
    broot.rmdir()
    broot.symlink_to(out, target_is_directory=True)
    before = _snapshot(out)
    with pytest.raises(store.StoreError, match="symlink"):
        store.gc(bpaths, keep=0)
    assert any("symlink" in p for p in store.verify(bpaths, res.genid))
    assert _snapshot(out) == before


@pytest.mark.parametrize("name", [*store.STORE_DIRS, "engines/group-core"])
def test_every_store_dir_linked_after_sync_is_refused(
    bpaths, fake_engines, fake_installer, tmp_path, name
):
    """Each working dir of the store, and each engine group dir (review G2), moved to
    another disk and linked back: sync and gc refuse, verify reports it, and nothing
    outside changes. Through a linked group dir, sync would build a venv there."""
    res, _doc = _synced(bpaths, fake_engines, fake_installer)
    out = _outside(tmp_path)
    d = bpaths.store / name
    if d.is_dir():
        for child in d.iterdir():
            child.rename(out / child.name)  # the operator moved it with the link
        d.rmdir()
    d.symlink_to(out, target_is_directory=True)
    (bpaths.store / "current").unlink()  # sync would otherwise only check the live one
    before = _snapshot(out)
    want = f"{name} is a symlink"
    with pytest.raises(store.StoreError, match=want):
        store.sync(bpaths)
    with pytest.raises(store.StoreError, match=want):
        store.gc(bpaths, keep=0)
    assert any(want in p for p in store.verify(bpaths, res.genid))
    assert _snapshot(out) == before


def test_gc_unlinks_an_unreferenced_venv_slot_that_is_a_link(
    bpaths, fake_engines, fake_installer, tmp_path
):
    """A link in a group dir where an old venv would be (review G3): gc removes the
    link, never its target, and keeps the live venv."""
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    out = _outside(tmp_path)
    before = _snapshot(out)
    group = bpaths.engines_dir / "group-core"
    slot = group / "0123456789abcdef-old"
    slot.symlink_to(out, target_is_directory=True)
    dropped = store.gc(bpaths, keep=0)
    assert "engines/group-core/0123456789abcdef-old" in dropped
    assert not slot.is_symlink() and not slot.exists()
    assert _snapshot(out) == before
    assert store.verify(bpaths, res.genid) == []
    assert Path(doc["groups"]["core"]["venv"]).is_dir()


@pytest.mark.parametrize("op", ["sync", "gc"])
def test_a_link_inside_a_revision_folder_is_never_followed(
    bpaths, fake_engines, fake_installer, tmp_path, op
):
    """A symlink planted inside a registry: sync refuses the registry and moves it
    aside, gc of an unused registry deletes the link only. The target stays."""
    res, doc = _synced(bpaths, fake_engines, fake_installer)
    out = _outside(tmp_path)
    before = _snapshot(out)
    reg = Path(doc["browsers"]["path"])
    (reg / "chromium-1248" / "escape").symlink_to(out, target_is_directory=True)
    assert store.verify(bpaths, res.genid) == ["browsers: chromium-1248 changed since sync"]
    if op == "sync":
        (bpaths.store / "current").unlink()
        store.sync(bpaths)
        assert store.verify(bpaths, res.genid) == []
        assert any(p.name.startswith(".bad-") for p in reg.parent.iterdir())
    else:
        stale = reg.parent / "0123456789abcdef"
        reg.rename(stale)  # no generation names it any more
        linked = reg.parent / "fedcba9876543210"  # a registry-like name that is a link
        linked.symlink_to(out, target_is_directory=True)
        dropped = store.gc(bpaths, keep=5)
        assert "browsers/0123456789abcdef" in dropped and not stale.exists()
        assert "browsers/fedcba9876543210" in dropped and not linked.is_symlink()
    assert _snapshot(out) == before


@pytest.mark.parametrize("spelling", ["link", "relative", "trailing-slash"])
def test_gc_through_another_spelling_of_the_store_keeps_the_live_trees(
    bpaths, fake_engines, fake_installer, tmp_path, monkeypatch, spelling
):
    import dataclasses

    res, doc = _synced(bpaths, fake_engines, fake_installer)
    if spelling == "link":
        alias = tmp_path / "store-alias"
        alias.symlink_to(bpaths.store, target_is_directory=True)
    elif spelling == "relative":
        monkeypatch.chdir(bpaths.store.parent)
        alias = Path(bpaths.store.name)
    else:
        alias = Path(str(bpaths.store) + "/")
    other = dataclasses.replace(bpaths, store=alias)
    assert store.gc(other, keep=0) == []
    assert store.verify(bpaths, res.genid) == []


# --- the lock-time install (review F5) ------------------------------------------------

EXPORT = """greenlet==3.5.6 ; platform_machine == 'x86_64' \\
    --hash=sha256:aa \\
    --hash=sha256:bb
    # via playwright
playwright==1.66.0 \\
    --hash=sha256:cc
    # via scrapling
pyee==14.0.0 \\
    --hash=sha256:dd
    # via
    #   patchright
    #   playwright
typing-extensions==4.15.0 \\
    --hash=sha256:ee
    # via pyee
scrapling==0.4 \\
    --hash=sha256:ff
"""

CORE_UV_LOCK = """
[[package]]
name = "scrapling"
version = "0.4"
dependencies = [{ name = "playwright" }, { name = "lxml" }]

[[package]]
name = "playwright"
version = "1.66.0"
dependencies = [{ name = "greenlet" }, { name = "pyee" }]

[[package]]
name = "pyee"
version = "14.0.0"
dependencies = [{ name = "typing-extensions" }]

[[package]]
name = "greenlet"
version = "3.5.6"

[[package]]
name = "typing-extensions"
version = "4.15.0"
"""


def test_lock_python_installs_the_core_pins_with_hashes_and_no_cache(tmp_path, monkeypatch):
    core = tmp_path / "core"
    core.mkdir()
    (core / "uv.lock").write_text(CORE_UV_LOCK)
    work = tmp_path / "store" / "tmp"
    work.mkdir(parents=True)
    calls: list[tuple[list[str], dict]] = []

    def run(argv, *, env=None, what="", cwd=None):
        calls.append((list(argv), dict(env or {})))
        if argv[1] == "venv":
            Path(argv[-1]).mkdir()
        return EXPORT if argv[1] == "export" else ""

    monkeypatch.setattr(browsers, "run", run)
    python = browsers.lock_python(core, "playwright", work)
    venv = work / "lock-venv-playwright"
    assert python == [str(venv / "bin" / "python"), "-I", "-B"]
    export, mkvenv, sync = calls
    assert export[0][:3] == ["uv", "export", "--frozen"] and str(core) in export[0]
    assert mkvenv[0][:3] == ["uv", "venv", "--no-cache"]
    assert sync[0][:5] == ["uv", "pip", "sync", "--no-cache", "--require-hashes"]
    assert all(c[1]["TMPDIR"] == str(work) for c in calls)
    picked = (venv / "fw-requirements.txt").read_text()
    names = [line.split("==")[0] for line in picked.splitlines() if line[:1].isalpha()]
    assert names == ["greenlet", "playwright", "pyee", "typing-extensions"]  # not scrapling
    assert "--hash=sha256:cc" in picked and "platform_machine" in picked


def test_lock_python_refuses_a_package_without_hashes(tmp_path, monkeypatch):
    core = tmp_path / "core"
    core.mkdir()
    (core / "uv.lock").write_text(CORE_UV_LOCK)
    monkeypatch.setattr(browsers, "run", lambda argv, **kw: "playwright==1.66.0\n")
    with pytest.raises(browsers.BrowserError, match="no hashes"):
        browsers.lock_python(core, "playwright", tmp_path)
    monkeypatch.setattr(browsers, "run", lambda argv, **kw: EXPORT)
    with pytest.raises(browsers.BrowserError, match="patchright is not in"):
        browsers.lock_python(core, "patchright", tmp_path)


def test_the_installer_ignores_the_callers_playwright_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_DOWNLOAD_HOST", "https://mirror.invalid")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/elsewhere")
    monkeypatch.setenv("npm_config_proxy", "http://proxy.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "http://keep.invalid")
    env = browsers.installer_environ(tmp_path / "reg", tmp_path / "tmp")
    assert "PLAYWRIGHT_DOWNLOAD_HOST" not in env and "npm_config_proxy" not in env
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(tmp_path / "reg")
    assert env["TMPDIR"] == str(tmp_path / "tmp") and env["HTTPS_PROXY"] == "http://keep.invalid"


def test_install_runs_with_the_installer_environ(bpaths, tmp_path, monkeypatch):
    import subprocess

    seen = {}

    def fake_run(argv, *, env, **kw):
        seen["argv"], seen["env"] = argv, env
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("PLAYWRIGHT_DOWNLOAD_HOST", "https://mirror.invalid")
    monkeypatch.setattr(browsers.subprocess, "run", fake_run)
    s = next(s for s in config.load(bpaths, use_local=False).specs() if s.id == "pr")
    browsers.install(["py"], s, tmp_path / "reg", tmp_path / "tmp")
    assert seen["argv"] == ["py", "-m", "patchright", "install", "chromium"]
    assert "PLAYWRIGHT_DOWNLOAD_HOST" not in seen["env"]
    assert seen["env"]["TMPDIR"] == str(tmp_path / "tmp")
