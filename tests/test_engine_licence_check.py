import runpy
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_engine_licences.py"


@pytest.mark.parametrize(("licence", "status"), [("MIT", 0), ("GPL-3.0-only", 1), ("", 1)])
def test_changed_lock_entry_uses_declared_licence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], licence: str, status: int
) -> None:
    main = runpy.run_path(str(SCRIPT))["main"]
    old = {"package": [{"name": "fixture", "version": "1.0"}]}
    new = {"package": [{"name": "fixture", "version": "2.0"}]}
    monkeypatch.setitem(main.__globals__, "git", lambda *_args: "uv.lock")
    monkeypatch.setitem(main.__globals__, "before", lambda _base, p: old if p == "uv.lock" else {})
    monkeypatch.setitem(
        main.__globals__,
        "read",
        lambda p: (
            new
            if p == "uv.lock"
            else {"fixture==2.0": licence}
            if p.endswith("dependency-licences.toml")
            else {}
        ),
    )
    assert main("base") == status
    out = capsys.readouterr().out
    assert f"fixture==2.0: {licence or 'undeclared'}" in out
    assert "fixture==1.0" not in out


def test_non_pin_change_skips_the_review(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main = runpy.run_path(str(SCRIPT))["main"]
    monkeypatch.setitem(main.__globals__, "git", lambda *_args: "README.md")
    assert main("base") == 0
    assert not capsys.readouterr().out
