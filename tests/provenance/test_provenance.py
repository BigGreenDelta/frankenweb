"""provenance.py on a small synthetic upstream and fork, built in tmp_path."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

MARKER = "zebra_upstream_marker"
CORE = [f"value_{i} = transform_{i}(payload, {MARKER}_{i}, scale={i * 3})" for i in range(30)]
TOOL_SRC = '''from fastmcp import FastMCP
from pydantic import Field
from typing import Annotated

mcp = FastMCP("t")
SERVER_INSTRUCTIONS = """Use fetch to read
one page."""


@mcp.tool(task=True)
async def fetch(
    url: Annotated[str, Field(description="The page to read.")],
):
    """Read one page.

    Returns Markdown.
    """
    return url


def helper():
    """Not a tool."""
'''


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return out.stdout


def write(path: Path, text: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text)


def commit(repo: Path, msg: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", msg)


@pytest.fixture
def repos(tmp_path: Path, git_env: None) -> tuple[Path, Path]:
    up = tmp_path / "upstream"
    up.mkdir()
    git(up, "init", "--quiet")
    write(up / "core.py", "\n".join(CORE) + "\n")
    write(up / "README.md", "# Up\n\nSome words here.\n")
    write(up / "uv.lock", "version = 1\n[[package]]\nname = 'x'\n")
    write(up / "docs" / ".gitkeep", "")
    write(up / "logo.png", b"\x89PNG\r\n\x1a\n\0\0\0binary")
    commit(up, "upstream start")

    fork = tmp_path / "fork"
    subprocess.run(["git", "clone", "--quiet", str(up), str(fork)], check=True)
    core = CORE.copy()
    core[4] = "value_4 = his_own_rewrite(payload)"
    core[5] = "value_5 = his_other_rewrite(payload)"
    write(fork / "core.py", "\n".join(core) + "\n")
    write(fork / "own.py", "\n".join(f"mine_{i} = his_function({i})" for i in range(10)) + "\n")
    write(fork / "icon.png", b"\x89PNG\r\n\x1a\n\0\0\0his icon")
    commit(fork, "his first commit")
    mixed = ["# his header line", "def his_entry():", "    return 1", ""] + CORE[10:21]
    write(fork / "mixed.py", "\n".join(mixed) + "\n")
    write(fork / "server.py", TOOL_SRC)
    write(fork / "uv.lock", "version = 1\n[[package]]\nname = 'x'\nname = 'y'\n")
    commit(fork, "his second commit")

    write(up / "README.md", "# Up\n\nSome words here, changed later.\n")
    commit(up, "upstream after the fork")
    return up, fork


def test_end_to_end(provenance: ModuleType, repos: tuple[Path, Path], tmp_path: Path) -> None:
    up, fork = repos
    out = tmp_path / "out"
    data = provenance.run(fork, str(up), "main", tmp_path / "work", out, 4)

    files = {f["path"]: f for f in data["files"]}
    t = data["totals"]
    assert t["files"] == len(files) == 9
    assert t["binary_files"] == 2
    assert t["his"] + t["upstream"] == t["lines"]
    assert sum(f["lines"] for f in files.values()) == t["lines"]
    assert len(data["his_commits"]) == 2
    assert data["upstream"]["fork_behind_upstream"] == 1

    assert files["core.py"]["his"] == 2
    assert files["core.py"]["his_blocks"][0]["start"] == 5
    assert files["core.py"]["his_blocks"][0]["end"] == 6
    assert files["core.py"]["verdict"] == "rewrite"
    assert files["core.py"]["origin"] == "upstream file"

    assert files["own.py"]["verdict"] == "move"
    assert files["own.py"]["origin"] == "fork-added"

    # Lines pasted from an upstream file stay upstream (-C -C -C).
    mixed = files["mixed.py"]
    assert mixed["upstream"] >= 11
    assert "core.py" in mixed["upstream_sources"]
    assert mixed["verdict"] == "rewrite"

    assert files["README.md"]["verdict"] == "skip"
    assert files["uv.lock"]["verdict"] == "skip"
    assert files["uv.lock"]["his"] > 0
    assert "lockfile" in files["uv.lock"]["reason"]
    assert files["docs/.gitkeep"]["verdict"] == "skip"
    assert files["logo.png"]["verdict"] == "skip"
    assert files["icon.png"]["verdict"] == "move"

    tools = {tl["name"]: tl for tl in data["tool_descriptions"]}
    assert set(tools) == {"fetch", "SERVER_INSTRUCTIONS"}
    assert tools["fetch"]["lines"] == 5  # Field description + 4 docstring lines
    assert tools["fetch"]["his"] == 5

    # The outputs carry no line text and no local paths.
    for name in ("provenance.json", "PROVENANCE.md"):
        text = (out / name).read_text()
        assert MARKER not in text
        assert str(tmp_path) not in text
    md = (out / "PROVENANCE.md").read_text()
    assert f"Check: {t['his']} his + {t['upstream']} upstream = {t['lines']} lines" in md
    assert json.loads((out / "provenance.json").read_text())["totals"] == t

    # The fork checkout is untouched: no new refs, no remote.
    assert git(fork, "remote").split() == ["origin"]
    assert "provenance" not in git(fork, "for-each-ref")


def test_rerun_is_stable(provenance: ModuleType, repos: tuple[Path, Path], tmp_path: Path) -> None:
    up, fork = repos
    a, b = tmp_path / "a", tmp_path / "b"
    provenance.run(fork, str(up), "main", tmp_path / "work", a, 2)
    provenance.run(fork, str(up), "main", tmp_path / "work", b, 8)
    for name in ("provenance.json", "PROVENANCE.md"):
        assert (a / name).read_text() == (b / name).read_text()


def test_compress_and_blocks(provenance: ModuleType) -> None:
    assert provenance.compress([7, 1, 2, 3, 8]) == [[1, 3], [7, 8]]
    assert provenance.blocks([(1, "a"), (2, "a"), (3, "b"), (5, "b")]) == [
        {"start": 1, "end": 2, "commit": "a"},
        {"start": 3, "end": 3, "commit": "b"},
        {"start": 5, "end": 5, "commit": "b"},
    ]


def test_parse_porcelain(provenance: ModuleType) -> None:
    sha = "a" * 40
    raw = (
        f"{sha} 1 1 2\nauthor X\nfilename src.py\n\tfirst\n"
        f"{sha} 2 2\nauthor X\nfilename other.py\n\tsecond\n"
    )
    lines = provenance.parse_porcelain(raw)
    assert [(b.line, b.commit, b.source_path, b.text) for b in lines] == [
        (1, sha, "src.py", "first"),
        (2, sha, "other.py", "second"),
    ]


@pytest.mark.parametrize(
    "line, trivial",
    [
        ("", True),
        ("    )", True),
        ("else:", True),
        ('"""', True),
        ("return value", False),
        ("x = compute(a)", False),
    ],
)
def test_is_trivial(provenance: ModuleType, line: str, trivial: bool) -> None:
    assert provenance.is_trivial(line) is trivial


@pytest.mark.parametrize(
    "path, cat",
    [
        ("crawler/fetch_chain.py", "code"),
        ("tests/test_x.py", "test"),
        ("tests/fixtures/a/b.json", "fixture"),
        ("crawler/skills/web/SKILL.md", "skill"),
        ("docs/usage/cli.md", "docs"),
        ("README.md", "docs"),
        ("pyproject.toml", "config"),
        ("Dockerfile", "code"),
        (".github/workflows/ci.yml", "config"),
    ],
)
def test_category(provenance: ModuleType, path: str, cat: str) -> None:
    assert provenance.category(path) == cat


def test_command_line(repos: tuple[Path, Path], tmp_path: Path) -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv not on PATH")
    up, fork = repos
    script = Path(__file__).resolve().parents[2] / "tools" / "provenance" / "provenance.py"
    res = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "--script",
            str(script),
            "--fork",
            str(fork),
            "--upstream",
            str(up),
            "--work-dir",
            str(tmp_path / "w"),
            "--out-dir",
            str(tmp_path / "o"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "9 files" in res.stdout
    assert (tmp_path / "o" / "provenance.json").exists()


# ---------------------------------------------------------------- edge cases

BLOCK = [f"entry_{i} = lookup_{i}(table, {MARKER}_block_{i}, depth={i + 7})" for i in range(10)]
CALLS_UP = [
    "alpha_call(",
    "    first_argument_value_for_alpha,",
    ")",
    "",
    "beta_call(",
    "    second_argument_value_for_beta,",
    ")",
]
CALLS_FORK = [
    "gamma_call(",
    "    his_argument_value_for_gamma,",
    ")",
    "",
    "delta_call(",
    "    his_argument_value_for_delta,",
    ")",
]


@pytest.fixture
def edge_repos(tmp_path: Path, git_env: None) -> tuple[Path, Path]:
    up = tmp_path / "upstream"
    up.mkdir()
    git(up, "init", "--quiet")
    write(up / "block.py", "\n".join(BLOCK) + "\n")
    write(up / "calls.py", "\n".join(CALLS_UP) + "\n")
    commit(up, "upstream start")

    fork = tmp_path / "fork"
    subprocess.run(["git", "clone", "--quiet", str(up), str(fork)], check=True)
    # Re-indent lines 3-8 under a new if: whitespace-only changes stay upstream (-w).
    block = [*BLOCK[:2], "if enabled:", *("    " + line for line in BLOCK[2:8]), *BLOCK[8:]]
    write(fork / "block.py", "\n".join(block) + "\n")
    # Rewrite every substantive line: only ")" and a blank line stay upstream.
    write(fork / "calls.py", "\n".join(CALLS_FORK) + "\n")
    # A non-ASCII path (git C-quotes it without -z).
    write(fork / "café.py", "a = 1\nb = 2\nc = 3\n")
    commit(fork, "his commit")
    return up, fork


def test_edge_cases(provenance: ModuleType, edge_repos: tuple[Path, Path], tmp_path: Path) -> None:
    up, fork = edge_repos
    data = provenance.run(fork, str(up), "main", tmp_path / "work", tmp_path / "out", 4)
    files = {f["path"]: f for f in data["files"]}

    block = files["block.py"]
    assert (block["his"], block["upstream"]) == (1, 10)
    assert block["his_blocks"] == [{"start": 3, "end": 3, "commit": data["his_commits"][0]["sha"]}]

    calls = files["calls.py"]
    assert (calls["his"], calls["upstream"], calls["upstream_trivial"]) == (4, 3, 3)
    assert calls["verdict"] == "move"
    assert "trivial" in calls["reason"]

    assert files["café.py"]["lines"] == 3
    assert files["café.py"]["his"] == 3
    assert data["totals"]["lines"] == 11 + 7 + 3


def test_tool_description_defaults_and_decorator_keywords(provenance: ModuleType) -> None:
    src = (
        '@mcp.tool(description="Search the web for pages.")\n'
        "async def search(\n"
        '    query: str = Field(default="", description="What to look for."),\n'
        "    *,\n"
        '    limit: int = Field(10, description="How many results."),\n'
        "):\n"
        "    return query\n"
    )
    spans = provenance.tool_description_spans(src)
    assert spans == [{"name": "search", "kind": "tool", "lines": [1, 3, 5]}]


def test_closed_stdin_with_an_open_pipe(edge_repos: tuple[Path, Path], tmp_path: Path) -> None:
    """git must not read the caller's stdin: an open pipe or a terminal would hang it."""
    if shutil.which("uv") is None:
        pytest.skip("uv not on PATH")
    up, fork = edge_repos
    script = Path(__file__).resolve().parents[2] / "tools" / "provenance" / "provenance.py"
    log = tmp_path / "log.txt"
    with log.open("wb") as out:
        proc = subprocess.Popen(
            [
                "uv",
                "run",
                "--no-project",
                "--script",
                str(script),
                "--fork",
                str(fork),
                "--upstream",
                str(up),
                "--work-dir",
                str(tmp_path / "w"),
                "--out-dir",
                str(tmp_path / "o"),
            ],
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:
            rc = proc.wait(timeout=120)
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.kill()
    assert rc == 0, log.read_text()
    assert "3 files" in log.read_text()
