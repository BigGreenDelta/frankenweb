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
    calls: list[tuple[str, str, Path]] = []
    versions = {"playwright": "1.66.0", "patchright": "1.64.4"}

    def install(python, spec, registry, tmpdir):
        version = versions[spec.kind]
        calls.append((spec.id, " ".join(python), registry))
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

    monkeypatch.setattr(browsers, "install", install)
    return {"calls": calls, "versions": versions}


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
    from frankenweb.paths import Paths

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
    # Each installs with the exact follows version, into a throwaway dir that is gone.
    assert all(
        "playwright==1.66.0" in c[1] or "patchright==1.64.4" in c[1]
        for c in fake_installer["calls"]
    )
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
