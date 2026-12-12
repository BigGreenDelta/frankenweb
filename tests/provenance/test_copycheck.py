"""copycheck: green on clean trees, red on planted upstream runs.

The upstream text used here is generated, so this file holds no upstream
code. The tests marked ``real_upstream`` read the real searxNcrawl source
from ``COPYCHECK_UPSTREAM`` (one or more directories, ``os.pathsep``
separated) and are skipped when it is not set, so the suite runs offline.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[2]


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return out.stdout


UPSTREAM_LINES = [f"result_{i} = compute_value_{i}(alpha, beta, gamma={i})" for i in range(40)]


def write(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    root = tmp_path / "upstream"
    write(root / "pkg" / "core.py", UPSTREAM_LINES)
    write(root / "LICENSE", ["MIT License", "", *[f"licence clause number {i}" for i in range(12)]])
    return root


def run(copycheck: ModuleType, target: Path, upstream: Path, *extra: str) -> int:
    return copycheck.main(
        ["--target", str(target), "--upstream", str(upstream), "--min-lines", "6", *extra]
    )


def test_clean_tree_is_green(copycheck: ModuleType, upstream: Path, tmp_path: Path) -> None:
    target = tmp_path / "target"
    write(target / "app.py", [f"own_line_{i} = mine({i})" for i in range(30)])
    assert run(copycheck, target, upstream) == 0


def test_planted_snippet_is_red(
    copycheck: ModuleType, upstream: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "target"
    planted = ["def mine():", *("    " + line for line in UPSTREAM_LINES[10:18]), "    return 1"]
    write(target / "app.py", planted)
    assert run(copycheck, target, upstream) == 1
    out = capsys.readouterr().out
    assert "app.py:2-9: 8 lines match upstream:pkg/core.py:11-18" in out
    assert "copycheck red" in out


def test_run_below_threshold_is_green(
    copycheck: ModuleType, upstream: Path, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    write(target / "app.py", ["x = 1", *UPSTREAM_LINES[3:8], "y = 2"])
    assert run(copycheck, target, upstream) == 0


def test_blank_and_trivial_lines_do_not_break_a_run(
    copycheck: ModuleType, upstream: Path, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    lines: list[str] = []
    for line in UPSTREAM_LINES[20:27]:
        lines += [line, "", ")", "import os"]
    write(target / "app.py", lines)
    assert run(copycheck, target, upstream) == 1


def test_licence_text_is_excluded_by_config(
    copycheck: ModuleType, upstream: Path, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    target.mkdir(exist_ok=True)
    shutil.copy(upstream / "LICENSE", target / "LICENSE")
    assert run(copycheck, target, upstream) == 0
    empty = tmp_path / "empty.toml"
    empty.write_text("")
    assert run(copycheck, target, upstream, "--config", str(empty)) == 1


def test_binary_files_are_skipped(copycheck: ModuleType, upstream: Path, tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "blob.bin").write_bytes(b"\0" + "\n".join(UPSTREAM_LINES).encode())
    assert run(copycheck, target, upstream) == 0


def test_git_source(copycheck: ModuleType, upstream: Path, tmp_path: Path, git_env: None) -> None:
    git(upstream, "init", "--quiet")
    git(upstream, "add", "-A")
    git(upstream, "commit", "--quiet", "-m", "upstream")
    target = tmp_path / "target"
    write(target / "app.py", UPSTREAM_LINES[:6])
    rc = copycheck.main(
        ["--target", str(target), "--min-lines", "6", "--upstream", f"git:{upstream}@main"]
    )
    assert rc == 1


def test_bad_source_is_a_usage_error(copycheck: ModuleType, tmp_path: Path) -> None:
    rc = copycheck.main(["--target", str(tmp_path), "--upstream", str(tmp_path / "nope")])
    assert rc == 2


def test_command_line_exit_codes(upstream: Path, tmp_path: Path) -> None:
    script = REPO / "tools" / "provenance" / "copycheck"
    target = tmp_path / "target"
    write(target / "app.py", UPSTREAM_LINES[:10])
    cmd = [str(script), "--target", str(target), "--upstream", str(upstream)]
    if shutil.which("uv") is None:
        pytest.skip("uv not on PATH")
    assert subprocess.run(cmd, capture_output=True).returncode == 1
    (target / "app.py").write_text("print('mine')\n")
    assert subprocess.run(cmd, capture_output=True).returncode == 0


def tracked_files(root: Path) -> list[str]:
    return [p for p in git(root, "ls-files", "-z").split("\0") if p]


def real_upstream_dirs() -> list[Path]:
    raw = os.environ.get("COPYCHECK_UPSTREAM", "")
    return [Path(p) for p in raw.split(os.pathsep) if p]


real_upstream = pytest.mark.skipif(
    not real_upstream_dirs(), reason="COPYCHECK_UPSTREAM not set (offline run)"
)


def upstream_args() -> list[str]:
    return [arg for d in real_upstream_dirs() for arg in ("--upstream", str(d))]


@real_upstream
def test_frankenweb_tree_is_green(copycheck: ModuleType) -> None:
    assert copycheck.main(["--target", str(REPO), *upstream_args()]) == 0


@real_upstream
def test_planted_real_upstream_snippet_is_red(copycheck: ModuleType, tmp_path: Path) -> None:
    copy = tmp_path / "frankenweb"
    for rel in tracked_files(REPO):
        dest = copy / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dest)
    source = real_upstream_dirs()[0] / "crawler" / "builder.py"
    snippet = source.read_text().splitlines()[20:60]
    write(copy / "src" / "planted.py", snippet)
    assert copycheck.main(["--target", str(copy), *upstream_args()]) == 1
