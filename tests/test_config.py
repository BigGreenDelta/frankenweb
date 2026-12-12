import pytest

from frankenweb import config


def test_merge_replaces_keys_and_adds_tables():
    base = {
        "schema": 1,
        "defaults": {"update": "patch"},
        "engines": {"a": {"kind": "pypi", "version": "1", "update": "patch"}},
    }
    local = {
        "defaults": {"update": "minor"},
        "engines": {"a": {"version": "2"}, "b": {"kind": "remote"}},
    }
    merged = config.merge(base, local)
    assert merged["engines"]["a"] == {"kind": "pypi", "version": "2", "update": "patch"}
    assert merged["engines"]["b"] == {"kind": "remote"}
    assert merged["defaults"]["update"] == "minor"
    assert base["engines"]["a"]["version"] == "1"  # base untouched


def test_hash_is_stable_and_order_free():
    a = {"engines": {"x": {"k": 1, "j": 2}}}
    b = {"engines": {"x": {"j": 2, "k": 1}}}
    assert config.config_sha256(a) == config.config_sha256(b)
    assert config.config_sha256(a) != config.config_sha256({"engines": {}})


def test_load_without_and_with_local(paths):
    cfg = config.load(paths)
    assert not cfg.has_local
    assert [s.id for s in cfg.enabled()] == ["http"]
    (paths.local / "engines.local.toml").write_text("[engines.bin]\nenabled = true\n")
    cfg2 = config.load(paths)
    assert cfg2.has_local and {s.id for s in cfg2.enabled()} == {"http", "bin"}
    assert cfg.sha256 != cfg2.sha256
    assert not (paths.local / "merged.toml").exists()  # merge stays in memory


def test_run_modes(paths):
    cfg = config.load(paths)
    assert cfg.spec("http").run_mode == "inproc"
    assert cfg.spec("bin").run_mode == "server"


@pytest.mark.parametrize(
    ("local", "message"),
    [
        ('[engines.x]\nkind = "nope"\n', "unknown kind"),
        ('[engines.x]\nkind = "cargo"\nlicence = "MIT"\ncost = "free"\n', "not supported yet"),
        ('[engines.x]\nkind = "pypi"\nlicence = "MIT"\ncost = "free"\n', "package and version"),
        ('[engines.http]\nupdate = "always"\n', "update must be"),
        ('[engines.http]\ncost = "cheap"\n', "cost must be"),
    ],
)
def test_validation_errors(paths, local, message):
    (paths.local / "engines.local.toml").write_text(local)
    with pytest.raises(config.ConfigError, match=message):
        config.load(paths)


def test_licence_gate_blocks_agpl_in_process(paths):
    (paths.local / "engines.local.toml").write_text(
        '[engines.x]\nkind = "pypi"\ngroup = "core"\npackage = "x"\nversion = "1"\n'
        'licence = "AGPL-3.0-only"\ncost = "free"\n'
    )
    with pytest.raises(config.ConfigError, match="may only run as server"):
        config.load(paths)


def test_licence_gate_allows_agpl_as_server(paths):
    (paths.local / "engines.local.toml").write_text(
        '[engines.x]\nkind = "github-release"\nrepo = "a/b"\ntag = "v1"\nasset = "a.tgz"\n'
        'licence = "AGPL-3.0-only"\ncost = "free"\n'
    )
    assert config.load(paths).spec("x").run_mode == "server"


def test_licence_gate_unknown_licence_in_process(paths):
    (paths.local / "engines.local.toml").write_text('[engines.http]\nlicence = "Proprietary"\n')
    with pytest.raises(config.ConfigError, match="allowlist"):
        config.load(paths)
