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


def _local(paths, text):
    (paths.local / "engines.local.toml").write_text(text)


@pytest.mark.parametrize("value", ['"false"', "0", '"no"'])
def test_enabled_must_be_a_bool(paths, value):
    """F11: a string or number never leaves an engine enabled by accident."""
    _local(paths, f"[engines.http]\nenabled = {value}\n")
    with pytest.raises(config.ConfigError, match="enabled must be a true or false"):
        config.load(paths)


@pytest.mark.parametrize(
    "text",
    [
        "[engine.http]\nenabled = false\n",  # top-level typo
        "[engines.http]\nenabeld = false\n",  # key typo
        '[engines.http]\nrun = { mdoe = "server" }\n',  # run key typo
        '[defaults]\nupdtae = "strict"\n',
    ],
)
def test_typos_are_errors(paths, text):
    """F12"""
    _local(paths, text)
    with pytest.raises(config.ConfigError, match="unknown"):
        config.load(paths)


@pytest.mark.parametrize(
    "licence",
    ["MIT AND GPL-3.0-only", "GPL-2.0-or-later WITH Classpath-exception-2.0", "(MIT OR GPL-3.0)"],
)
def test_licence_expressions_with_copyleft_stay_out_of_process(paths, licence):
    """F13: no prefix match; AND/WITH/parentheses mean every term must pass."""
    _local(paths, f'[engines.http]\nlicence = "{licence}"\n')
    with pytest.raises(config.ConfigError):
        config.load(paths)


def test_licence_or_choice_may_pick_the_permissive_term(paths):
    _local(paths, '[engines.http]\nlicence = "MIT OR GPL-3.0-only"\n')
    config.load(paths)


def test_core_group_is_in_process_whatever_run_mode_says(paths):
    """F13: AGPL with run.mode server in the core group would land in the core venv."""
    _local(paths, '[engines.http]\nlicence = "AGPL-3.0-only"\nrun = { mode = "server" }\n')
    with pytest.raises(config.ConfigError, match="core group run in-process|may only run"):
        config.load(paths)


@pytest.mark.parametrize("version", ['">=2.0"', '"~=0.5"', '"0.5.1"', '"==0.5.*"'])
def test_pypi_version_must_be_one_exact_pin(paths, version):
    """F14"""
    _local(paths, f"[engines.http]\nversion = {version}\n")
    with pytest.raises(config.ConfigError, match="exact pin"):
        config.load(paths)


@pytest.mark.parametrize("tag", ["latest", "main", "nightly"])
def test_release_tag_must_not_move(paths, tag):
    _local(paths, f'[engines.bin]\ntag = "{tag}"\n')
    with pytest.raises(config.ConfigError, match="can move"):
        config.load(paths)


@pytest.mark.parametrize(
    "text",
    ['[engines.http]\nrun = "server"\n', '[engines.http]\ncaps = "x"\n', "engines = 3\n"],
)
def test_wrong_types_are_config_errors(paths, text):
    """F15: a ConfigError, not a traceback."""
    _local(paths, text)
    with pytest.raises(config.ConfigError):
        config.load(paths)


def _pypi(eid: str, group: str, licence: str, mode: str | None = None, enabled: bool = True) -> str:
    run = f'run = {{ mode = "{mode}" }}\n' if mode else ""
    return (
        f'[engines.{eid}]\nkind = "pypi"\ngroup = "{group}"\npackage = "{eid}"\n'
        f'version = "==1.0.0"\nentry = "x:Y"\nlicence = "{licence}"\ncost = "free"\n'
        f"enabled = {str(enabled).lower()}\n{run}"
    )


def test_copyleft_server_may_not_share_a_group_with_a_worker(paths):
    """D2: one group is one venv; the MIT worker would run beside the AGPL package."""
    _local(paths, _pypi("w", "shared", "MIT") + _pypi("a", "shared", "AGPL-3.0-only", "server"))
    with pytest.raises(config.ConfigError, match="group shared: a must stay across"):
        config.load(paths)


def test_a_disabled_worker_still_counts_in_a_copyleft_group(paths):
    """Disabled engines are locked into the group venv too."""
    text = _pypi("w", "shared", "MIT", enabled=False) + _pypi(
        "a", "shared", "GPL-3.0-only", "service"
    )
    _local(paths, text)
    with pytest.raises(config.ConfigError, match="give it a group of its own"):
        config.load(paths)


def test_copyleft_server_alone_or_with_servers_is_fine(paths):
    """D2: a copyleft engine in its own group, or with other servers only, is accepted."""
    _local(
        paths,
        _pypi("a", "agpl", "AGPL-3.0-only", "server")
        + _pypi("s", "srv", "MIT", "server")
        + _pypi("b", "srv", "GPL-3.0-only", "service")
        + _pypi("w", "plain", "MIT"),
    )
    config.load(paths)


def test_lgpl_with_an_exception_may_run_in_process(paths):
    """Nit: an exception after WITH only adds permissions."""
    _local(paths, '[engines.http]\nlicence = "LGPL-2.1-only WITH Classpath-exception-2.0"\n')
    config.load(paths)


@pytest.mark.parametrize("tag", ["v0.2.9-latest", "nightly-2026-12-01", "stable_1"])
def test_release_tag_with_a_moving_part_is_refused(paths, tag):
    _local(paths, f'[engines.bin]\ntag = "{tag}"\n')
    with pytest.raises(config.ConfigError, match="can move"):
        config.load(paths)


@pytest.mark.parametrize("tag", ["v1.2.3", "release-2", "2026.12.01"])
def test_fixed_release_tags_are_accepted(paths, tag):
    _local(paths, f'[engines.bin]\ntag = "{tag}"\n')
    config.load(paths)


def test_a_browser_package_counts_in_a_copyleft_group(paths):
    """D2: the lock installs pypi entries of every section into the group venv."""
    browser = (
        '[browsers.b]\nkind = "pypi"\ngroup = "shared"\npackage = "b"\n'
        'version = "==1.0.0"\nentry = "x:Y"\nlicence = "MIT"\n'
    )
    _local(paths, _pypi("a", "shared", "AGPL-3.0-only", "server") + browser)
    with pytest.raises(config.ConfigError, match="group shared"):
        config.load(paths)


def _browser(group: str, licence: str | None) -> str:
    lic = f'licence = "{licence}"\n' if licence else ""
    return (
        f'[browsers.br]\nkind = "pypi"\ngroup = "{group}"\npackage = "bz"\n'
        f'version = "==1.0.0"\nentry = "x:Y"\n{lic}'
    )


def test_a_browser_pypi_entry_needs_a_licence(paths):
    """G3: it lands in a group venv like any engine."""
    _local(paths, _browser("core", None))
    with pytest.raises(config.ConfigError, match="br: no licence recorded"):
        config.load(paths)


def test_a_copyleft_browser_pypi_entry_may_not_run_as_a_worker(paths):
    """G3: alone in its own group, in the default worker mode."""
    _local(paths, _browser("brg", "AGPL-3.0-only"))
    with pytest.raises(config.ConfigError, match="may only run as server"):
        config.load(paths)


def test_a_permissive_browser_pypi_entry_is_accepted(paths):
    _local(paths, _browser("core", "Apache-2.0"))
    config.load(paths)


_W = (
    'kind = "pypi"\ngroup = "w"\npackage = "eng"\nversion = "==1.0"\n'
    'licence = "MIT"\ncost = "free"\n'
)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('exclude = "nltk"\n', "exclude must be a list"),
        ("exclude = []\n", "non-empty list of package names"),
        ('exclude = ["nltk>=3"]\n', "list of package names"),
        ('exclude = ["nltk", 3]\n', "list of package names"),
        ('exclude = ["Eng"]\n', "own package"),
    ],
)
def test_exclude_is_strict(paths, extra, message):
    (paths.local / "engines.local.toml").write_text(f"[engines.x]\n{_W}{extra}")
    with pytest.raises(config.ConfigError, match=message):
        config.load(paths)


def test_exclude_needs_a_group_of_its_own(paths):
    table = _W.replace('group = "w"', 'group = "core"')
    (paths.local / "engines.local.toml").write_text(f'[engines.x]\n{table}exclude = ["nltk"]\n')
    with pytest.raises(config.ConfigError, match="group of its own"):
        config.load(paths)


def test_exclude_is_only_a_pypi_key(paths):
    (paths.local / "engines.local.toml").write_text('[engines.bin]\nexclude = ["nltk"]\n')
    with pytest.raises(config.ConfigError, match="unknown key 'exclude'"):
        config.load(paths)


def test_a_group_project_leaves_excluded_packages_out(paths, monkeypatch, tmp_path):
    from frankenweb.kinds import pypi

    monkeypatch.setattr(pypi, "lock_project", lambda project: None)
    (paths.local / "engines.local.toml").write_text(
        f'[engines.x]\n{_W}exclude = ["NLTK", "py_yaml"]\n'
        f'[engines.y]\n{_W.replace("eng", "other")}exclude = ["nltk"]\n'
    )
    specs = [s for s in config.load(paths).specs() if s.group == "w"]
    doc = (pypi.write_group_project("w", specs, tmp_path / "w") / "pyproject.toml").read_text()
    import tomllib

    assert tomllib.loads(doc)["tool"]["uv"]["exclude-dependencies"] == ["nltk", "py-yaml"]
    plain = [
        config.EngineSpec(
            "x", "engines", {k: v for k, v in specs[0].table.items() if k != "exclude"}, {}
        )
    ]
    doc = (pypi.write_group_project("w", plain, tmp_path / "v") / "pyproject.toml").read_text()
    assert "exclude-dependencies" not in doc
