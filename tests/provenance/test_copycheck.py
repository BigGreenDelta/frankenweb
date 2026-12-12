"""copycheck: green on clean trees, red on planted upstream runs.

The upstream text used here is generated, so this file holds no upstream
code. The tests marked ``real_upstream`` read the real searxNcrawl source
from ``COPYCHECK_UPSTREAM`` (one or more directories, ``os.pathsep``
separated) and are skipped when it is not set, so the suite runs offline.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Sequence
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


def write(path: Path, lines: Sequence[str]) -> Path:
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
    # A text file: only the line detector applies (5 lines < 6).
    write(target / "app.txt", ["x = 1", *UPSTREAM_LINES[3:8], "y = 2"])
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


def test_copy_of_the_last_upstream_window_is_red(
    copycheck: ModuleType, upstream: Path, tmp_path: Path
) -> None:
    """The last window of an upstream file is indexed too."""
    target = tmp_path / "target"
    write(target / "notes.txt", UPSTREAM_LINES[-6:])
    assert run(copycheck, target, upstream) == 1


def test_min_lines_zero_is_a_usage_error(
    copycheck: ModuleType, upstream: Path, tmp_path: Path
) -> None:
    assert run(copycheck, tmp_path, upstream, "--min-lines", "0") == 2


# ---------------------------------------------------------------- evasions
#
# A generated upstream module, then one disguised copy per known evasion.
# Each copy must still be caught; the token detector must be the one that
# catches the Python-level disguises.

MODULE = '''"""Synthetic upstream module for the copy detector tests."""

LINK_PATTERN = compile_pattern("href=([a-z/]+)")


def fetch_page(session, url, retries=3):
    """Fetch one page, retrying on throttling."""
    headers = {"User-Agent": "synthetic-agent/1.0", "Accept": "text/html"}
    for attempt in range(retries):
        response = session.get(url, headers=headers, timeout=attempt + 5)
        if response.status_code == 200:
            return response.text
        if response.status_code in (429, 503):
            session.sleep(attempt * 2)
            continue
        raise ValueError(f"unexpected status {response.status_code} for {url}")
    return None


def parse_links(html, base_url):
    links = []
    for match in LINK_PATTERN.finditer(html):
        href = match.group("href")
        if href.startswith("#") or href.startswith("mailto:"):
            continue
        links.append(base_url.rstrip("/") + "/" + href.lstrip("/"))
    return sorted(set(links))


def summarise(pages, limit=10):
    title = "Résumé of fetched pages"
    rows = [title, "=" * len(title)]
    for index, page in enumerate(pages[:limit]):
        rows.append(f"{index + 1}. {page['url']} ({len(page['text'])} chars)")
    return "\\n".join(rows)
'''


def quote_swap(src: str) -> str:
    return (
        src.replace('"', "'")
        .replace("page['url']", 'page["url"]')
        .replace("page['text']", 'page["text"]')
    )


def comment_interleave(src: str) -> str:
    out = []
    for n, line in enumerate(src.splitlines(), 1):
        out.append(line)
        if n % 3 == 0 and line.strip():
            indent = line[: len(line) - len(line.lstrip())]
            out.append(f"{indent}# reviewed {n}")
    return "\n".join(out) + "\n"


def rename(src: str) -> str:
    for old, new in [
        ("response", "reply"),
        ("session", "client"),
        ("attempt", "try_no"),
        ("links", "found"),
        ("href", "target"),
        ("fetch_page", "get_page"),
    ]:
        src = re.sub(rf"\b{old}\b", new, src)
    return src


def reformat(src: str) -> str:
    """What a formatter does at a short line length: split calls, add commas."""
    src = src.replace(
        "response = session.get(url, headers=headers, timeout=attempt + 5)",
        "response = session.get(\n            url,\n            headers=headers,\n"
        "            timeout=attempt + 5,\n        )",
    )
    src = src.replace(
        'headers = {"User-Agent": "synthetic-agent/1.0", "Accept": "text/html"}',
        'headers = {\n        "User-Agent": "synthetic-agent/1.0",\n'
        '        "Accept": "text/html",\n    }',
    )
    return src.replace("    links = []\n", "    links = [\n    ]\n")


def docstrings_added(src: str) -> str:
    return src.replace("):\n    ", '):\n    """Added by hand."""\n    ', 3)


def everything(src: str) -> str:
    return comment_interleave(rename(quote_swap(reformat(src))))


PY_EVASIONS = {
    "quotes": quote_swap,
    "comments": comment_interleave,
    "rename": rename,
    "reformat": reformat,
    "docstrings": docstrings_added,
    "all at once": everything,
}


@pytest.fixture
def py_upstream(tmp_path: Path) -> Path:
    root = tmp_path / "upstream"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "web.py").write_text(MODULE)
    return root


def matches(copycheck: ModuleType, target: Path, upstream: Path) -> list:
    lines, tokens = copycheck.build_indexes([("up", upstream)], 6, 50, [])
    return copycheck.scan_tree(target, lines, tokens, [])


@pytest.mark.parametrize("name", list(PY_EVASIONS))
def test_python_evasion_is_caught_by_tokens(
    copycheck: ModuleType, py_upstream: Path, tmp_path: Path, name: str
) -> None:
    target = tmp_path / "target"
    disguised = PY_EVASIONS[name](MODULE)
    assert disguised != MODULE
    write(target / "mine.py", disguised.splitlines())
    found = matches(copycheck, target, py_upstream)
    token_hits = [m for m in found if m.detector == "tokens"]
    assert token_hits, f"{name}: no token match"
    covered = sum(m.size for m in token_hits)
    assert covered >= 150, f"{name}: only {covered} tokens matched"
    assert copycheck.main(["--target", str(target), "--upstream", str(py_upstream)]) == 1


def test_quote_swap_alone_is_caught_by_lines(
    copycheck: ModuleType, py_upstream: Path, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    write(target / "notes.md", quote_swap(MODULE).splitlines())
    found = matches(copycheck, target, py_upstream)
    assert [m for m in found if m.detector == "lines"]


@pytest.mark.parametrize("encoding", ["latin-1", "utf-16", "utf-16-le"])
def test_reencoded_copy_is_caught(
    copycheck: ModuleType, py_upstream: Path, tmp_path: Path, encoding: str
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "mine.py").write_bytes(MODULE.encode(encoding))
    assert copycheck.main(["--target", str(target), "--upstream", str(py_upstream)]) == 1


def test_copy_under_an_excluded_name_is_caught(
    copycheck: ModuleType, py_upstream: Path, tmp_path: Path
) -> None:
    """Exclusions apply to the upstream index only, not to target names."""
    target = tmp_path / "target"
    write(target / "vendor.lock", MODULE.splitlines())
    write(target / "LICENSE", MODULE.splitlines())
    rc = copycheck.main(
        ["--target", str(target), "--upstream", str(py_upstream), "--exclude", "*.lock"]
    )
    assert rc == 1


INDEPENDENT = '''"""Independent code with a similar job: must not match."""


def download(client, address, attempts=2):
    accept = {"Accept": "application/json"}
    for n in range(attempts):
        result = client.request("GET", address, headers=accept)
        if result.ok:
            return result.json()
        client.wait(n + 1)
    raise RuntimeError("gave up on " + address)


def collect(document, root):
    seen = {}
    for item in document.select("a[href]"):
        seen[item["href"]] = root + item["href"]
    return list(seen.values())
'''


def test_independent_code_is_green(
    copycheck: ModuleType, py_upstream: Path, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    write(target / "mine.py", INDEPENDENT.splitlines())
    assert matches(copycheck, target, py_upstream) == []


@pytest.mark.parametrize(
    "line, expected",
    [
        ("important_value = compute(1)", "important_value=compute(1)"),
        ("import os", None),
        ("from a.b import c", None),
        ("    # a comment line here", None),
        ("x = 'quoted text'", 'x="quotedtext"'),
    ],
)
def test_normalise_line(copycheck: ModuleType, line: str, expected: str | None) -> None:
    assert copycheck.normalise_line(line, False) == expected


def test_markdown_heading_is_kept(copycheck: ModuleType) -> None:
    assert copycheck.normalise_line("# Installation guide", True) == "#Installationguide"


def test_python_units_drop_docstrings_comments_and_trailing_commas(copycheck: ModuleType) -> None:
    src = 'def f(a, b,):\n    """Doc."""\n    # note\n    return g(a, "x" \'y\')\n'
    units = [t for _, t in copycheck.python_units(src)]
    assert units == [
        "def",
        "N",
        "(",
        "N",
        ",",
        "N",
        ")",
        ":",
        "return",
        "N",
        "(",
        "N",
        ",",
        "Sxy",
        ")",
    ]


def test_quote_style_inside_strings_is_unified(copycheck: ModuleType) -> None:
    a = copycheck.python_units("x = f'{row[\"key\"]} it\\'s'\n")
    b = copycheck.python_units("x = f\"{row['key']} it's\"\n")
    assert a == b


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_utf16_text_is_read(copycheck: ModuleType, encoding: str) -> None:
    assert copycheck.decode("x = 1\n".encode(encoding)) == "x = 1\n"


def test_binary_is_not_read(copycheck: ModuleType) -> None:
    assert copycheck.decode(bytes(range(256)) * 4) is None
