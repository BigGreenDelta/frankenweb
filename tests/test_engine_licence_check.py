import io
import json
import runpy
from email.message import Message
from http.client import IncompleteRead
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_engine_licences.py"
GROUP_LOCK = "engines/groups/example/uv.lock"
OVERRIDES = "docs/provenance/dependency-licences.toml"


def setup_diff(monkeypatch: pytest.MonkeyPatch, files: list[str], old: dict, new: dict):
    main = runpy.run_path(str(SCRIPT))["main"]
    monkeypatch.setitem(main.__globals__, "git", lambda *_args: "\n".join(files))
    monkeypatch.setitem(main.__globals__, "before", lambda _base, path: old.get(path, {}))
    monkeypatch.setitem(main.__globals__, "read", lambda path: new.get(path, {}))
    return main


def lock_row(name: str, version: str) -> dict:
    return {
        "name": name,
        "version": version,
        "source": {"registry": "https://pypi.org/simple"},
    }


@pytest.mark.parametrize(
    ("name", "licence"),
    [
        ("numpy", "BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0"),
        ("regex", "Apache-2.0 AND CNRI-Python"),
        ("chardet", "0BSD"),
    ],
)
def test_permissive_transitives_pass_without_overrides(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str, licence: str
) -> None:
    old = {"package": [lock_row(name, "1.0"), lock_row("same", "1.0")]}
    new = {
        "package": [
            lock_row(name, "2.0"),
            lock_row("remote-demo", "2.0"),
            lock_row("same", "1.0"),
        ]
    }
    main = setup_diff(
        monkeypatch,
        ["uv.lock", GROUP_LOCK],
        {"uv.lock": old},
        {"uv.lock": new, GROUP_LOCK: {"package": [lock_row("remote-demo", "2.0")]}},
    )
    metadata = Message()
    metadata["License-Expression"] = licence
    metadata["License"] = "GPL-3.0-only"

    def distribution(package: str) -> SimpleNamespace:
        if package == name:
            return SimpleNamespace(version="2.0", metadata=metadata, read_text=lambda _: None)
        raise PackageNotFoundError(package)

    requests = []

    def urlopen(url: str, *, timeout: int) -> io.BytesIO:
        requests.append(url)
        info = {"classifiers": ["License :: OSI Approved :: Apache Software License"]}
        return io.BytesIO(json.dumps({"info": info}).encode())

    monkeypatch.setitem(main.__globals__, "distribution", distribution)
    monkeypatch.setitem(main.__globals__, "urlopen", urlopen)
    assert main("base") == 0
    assert requests == ["https://pypi.org/pypi/remote-demo/2.0/json"]
    out = capsys.readouterr().out
    assert f"{name}==2.0: {licence}" in out
    assert "remote-demo==2.0: Apache-2.0" in out
    assert f"{name}==1.0" not in out
    assert "same==1.0" not in out


@pytest.mark.parametrize(
    ("info", "override", "error"),
    [
        ({"license": "GPL-3.0-only"}, "", "GPL-3.0-only is disallowed"),
        ({"license": "Custom terms"}, "", "could not determine Python dependency licence"),
        (
            {"classifiers": ["License :: OSI Approved :: GNU General Public License v3 (GPLv3)"]},
            "",
            "GPL-3.0-only is disallowed",
        ),
        ({}, "MIT", ""),
    ],
)
def test_legacy_licences_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    info: dict,
    override: str,
    error: str,
) -> None:
    main = setup_diff(
        monkeypatch,
        ["uv.lock"],
        {},
        {
            "uv.lock": {"package": [lock_row("fixture", "2.0")]},
            OVERRIDES: {"fixture==2.0": override},
        },
    )

    def distribution(name: str) -> None:
        raise PackageNotFoundError(name)

    def urlopen(url: str, *, timeout: int) -> io.BytesIO:
        assert not override
        return io.BytesIO(json.dumps({"info": info}).encode())

    monkeypatch.setitem(main.__globals__, "distribution", distribution)
    monkeypatch.setitem(main.__globals__, "urlopen", urlopen)
    assert main("base") == bool(error)
    err = capsys.readouterr().err
    if error:
        assert "fixture==2.0" in err
        assert error in err
    else:
        assert not err


def test_bare_override_and_exact_version_precedence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main = setup_diff(
        monkeypatch,
        ["uv.lock", GROUP_LOCK],
        {},
        {
            "uv.lock": {"package": [lock_row("fixture", "1.0"), lock_row("fixture", "2.0")]},
            GROUP_LOCK: {"package": [lock_row("fixture", "3.0")]},
            OVERRIDES: {
                "fixture": "BSL-1.0 AND HPND",
                "fixture==2.0": "GPL-3.0-only",
                "fixture==3.0": "HPND-unknown",
            },
        },
    )
    monkeypatch.setitem(
        main.__globals__, "locked_licence", lambda *_: pytest.fail("unexpected package lookup")
    )
    assert main("base") == 1
    out = capsys.readouterr()
    assert "fixture==1.0: BSL-1.0 AND HPND" in out.out
    assert "fixture==1.0" not in out.err
    assert "fixture==2.0: Python dependency licence GPL-3.0-only is disallowed" in out.err
    assert "fixture==3.0: Python dependency licence HPND-unknown is disallowed" in out.err


@pytest.mark.parametrize("error", [OSError("connection lost"), IncompleteRead(b"partial")])
def test_pypi_lookup_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    main = setup_diff(
        monkeypatch, ["uv.lock"], {}, {"uv.lock": {"package": [lock_row("fixture", "2.0")]}}
    )

    def distribution(name: str) -> None:
        raise PackageNotFoundError(name)

    def urlopen(url: str, *, timeout: int) -> io.BytesIO:
        raise error

    monkeypatch.setitem(main.__globals__, "distribution", distribution)
    monkeypatch.setitem(main.__globals__, "urlopen", urlopen)
    assert main("base") == 1
    assert capsys.readouterr().err == "fixture==2.0: PyPI lookup failed, rerun the job\n"


@pytest.mark.parametrize("path", ["engines.toml", "engines.lock"])
@pytest.mark.parametrize(("licence", "status"), [("MIT", 0), ("GPL-3.0-only", 1)])
def test_changed_engine_pins_use_declared_licence(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    path: str,
    licence: str,
    status: int,
) -> None:
    spec = {"kind": "pypi", "package": "fixture", "version": "==2.0", "licence": licence}
    config = {"engines": {"fixture": spec}}
    lock = {"engines": {"fixture": {"resolved": "fixture==2.0"}}}
    previous = {"engines.toml": config, "engines.lock": lock}
    if path == "engines.toml":
        previous[path] = {"engines": {"fixture": dict(spec, version="==1.0")}}
    else:
        previous[path] = {"engines": {"fixture": {"resolved": "fixture==1.0"}}}
    main = setup_diff(monkeypatch, [path], previous, {"engines.toml": config, "engines.lock": lock})
    monkeypatch.setitem(
        main.__globals__, "locked_licence", lambda *_: pytest.fail("unexpected package lookup")
    )
    assert main("base") == status
    out = capsys.readouterr()
    assert f"fixture: {licence}" in out.out
    assert ("may only run as server" in out.err) == bool(status)


def test_non_pin_change_skips_the_review(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main = runpy.run_path(str(SCRIPT))["main"]
    monkeypatch.setitem(main.__globals__, "git", lambda *_args: "README.md")
    assert main("base") == 0
    assert not capsys.readouterr().out
