#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Provenance pass over the searxNcrawl fork.

Sorts every line of every file in the fork into one of two groups:

- his: written by a commit that is only in the fork (``upstream..fork``)
- upstream: written by a commit that upstream also has

The blame runs with ``-w -C -C -C``, so lines copied or moved in from other
files keep the commit that first wrote them. A fork-added file that carries
pasted upstream lines therefore shows those lines as upstream.

Outputs (no line text, only paths, line ranges and commit ids):

- ``provenance.json``: machine-readable, per file and per line range
- ``PROVENANCE.md``: per file counts and a verdict (move, rewrite, skip)

The fork checkout is only read. The script clones it into a work directory
and fetches upstream there, so the user's checkout never changes.

Usage::

    uv run tools/provenance/provenance.py --fork ../searxNcrawl \\
        --upstream https://github.com/DasDigitaleMomentum/searxNcrawl.git
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

DEFAULT_UPSTREAM = "https://github.com/DasDigitaleMomentum/searxNcrawl.git"
UPSTREAM_REF = "refs/provenance/upstream"
FORK_REF = "refs/provenance/fork"
BLAME_FLAGS = ["-w", "-C", "-C", "-C", "--line-porcelain"]

# Verdicts decided by path, before the line counts are looked at.
# Each entry: (glob, verdict, reason).
OVERRIDES: list[tuple[str, str, str]] = [
    ("uv.lock", "skip", "lockfile: frankenweb generates its own"),
    ("*/uv.lock", "skip", "lockfile: frankenweb generates its own"),
    ("LICENSE", "skip", "frankenweb has its own MIT licence"),
    ("CHANGELOG.md", "skip", "release history of searxncrawl; frankenweb starts its own"),
]

# Lines that carry no expression of their own. They may sit in a file that
# otherwise moves as a whole; they are still listed in the JSON.
TRIVIAL_WORDS = {
    "else:",
    "try:",
    "pass",
    "return",
    "break",
    "continue",
    "finally:",
    "except:",
    "}",
    "]",
    ")",
    "...",
}

HEADER_RE = re.compile(r"^([0-9a-f]{40}) (\d+) (\d+)(?: (\d+))?$")


def git(repo: Path, *args: str, check: bool = True) -> str:
    # stdin is closed: a git command that reads stdin must never wait on a terminal.
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    return out.stdout.decode("utf-8", errors="replace")


def is_trivial(text: str) -> bool:
    s = text.strip()
    if s in TRIVIAL_WORDS:
        return True
    return sum(ch.isalnum() for ch in s) < 3


def category(path: str) -> str:
    p = path.lower()
    name = p.rsplit("/", 1)[-1]
    if p.startswith("tests/fixtures/") or "/fixtures/" in p:
        return "fixture"
    if p.startswith("tests/") or "/tests/" in p or name.startswith("test_"):
        return "test"
    if "/skills/" in p and name == "skill.md":
        return "skill"
    if p.startswith("docs/") or name.endswith((".md", ".rst", ".txt")):
        return "docs"
    if name.endswith((".py", ".sh", ".tape")) or name == "dockerfile":
        return "code"
    return "config"


def compress(lines: list[int]) -> list[list[int]]:
    """[1,2,3,7,8] -> [[1,3],[7,8]]."""
    out: list[list[int]] = []
    for n in sorted(lines):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def blocks(owners: list[tuple[int, str]]) -> list[dict]:
    """Group consecutive lines with the same commit into blocks."""
    out: list[dict] = []
    for line, sha in owners:
        if out and out[-1]["commit"] == sha and out[-1]["end"] == line - 1:
            out[-1]["end"] = line
        else:
            out.append({"start": line, "end": line, "commit": sha})
    return out


@dataclass
class BlameLine:
    line: int
    commit: str
    source_path: str
    text: str


def parse_porcelain(raw: str) -> list[BlameLine]:
    out: list[BlameLine] = []
    sha = ""
    final = 0
    source = ""
    for row in raw.split("\n"):
        if row.startswith("\t"):
            out.append(BlameLine(final, sha, source, row[1:]))
            continue
        m = HEADER_RE.match(row)
        if m:
            sha, final = m.group(1), int(m.group(3))
            continue
        if row.startswith("filename "):
            source = row[len("filename ") :]
    return out


@dataclass
class FileResult:
    path: str
    category: str
    origin: str
    binary: bool
    lines: int
    his: int = 0
    upstream: int = 0
    upstream_trivial: int = 0
    his_blocks: list[dict] = field(default_factory=list)
    upstream_ranges: list[list[int]] = field(default_factory=list)
    upstream_sources: list[str] = field(default_factory=list)
    added_by: str | None = None
    added_by_his: bool | None = None
    verdict: str = ""
    reason: str = ""


def decide(res: FileResult) -> None:
    for glob, verdict, reason in OVERRIDES:
        if fnmatch(res.path, glob):
            res.verdict, res.reason = verdict, reason
            return
    if res.lines == 0:
        if res.added_by_his:
            res.verdict, res.reason = "move", "no text lines; added by his commit"
        else:
            res.verdict, res.reason = "skip", "no text lines; added by an upstream commit"
        return
    substantive = res.upstream - res.upstream_trivial
    if res.his == 0:
        res.verdict = "skip"
        res.reason = "all lines upstream: nothing of his to port"
    elif substantive == 0:
        res.verdict = "move"
        res.reason = (
            "all lines his"
            if res.upstream == 0
            else (
                f"all substantive lines his; {res.upstream} trivial upstream lines"
                " (blank or punctuation)"
            )
        )
    else:
        res.verdict = "rewrite"
        res.reason = (
            f"port his {res.his} lines; rewrite {substantive} substantive"
            " upstream lines from a behaviour description"
        )


def blame_file(repo: Path, rev: str, path: str) -> list[BlameLine]:
    raw = git(repo, "blame", *BLAME_FLAGS, rev, "--", path)
    return parse_porcelain(raw)


def tool_description_spans(source: str) -> list[dict]:
    """Line spans of MCP tool description text in one Python file.

    Covers: the docstring of each function decorated with ``*.tool`` or
    ``*.tool(...)``, string constants inside its argument annotations and
    defaults (``Field(description=...)``), string keyword arguments of the
    decorator, and module-level ``*INSTRUCTIONS*`` / ``*DESCRIPTION*``
    assignments.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    spans: list[dict] = []

    def strings_in(node: ast.AST) -> list[tuple[int, int]]:
        found = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                found.append((sub.lineno, sub.end_lineno or sub.lineno))
            elif isinstance(sub, ast.JoinedStr):
                found.append((sub.lineno, sub.end_lineno or sub.lineno))
        return found

    def is_tool_decorator(dec: ast.expr) -> bool:
        target = dec.func if isinstance(dec, ast.Call) else dec
        return isinstance(target, ast.Attribute) and target.attr == "tool"

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decs = [d for d in node.decorator_list if is_tool_decorator(d)]
            if not decs:
                continue
            lines: set[int] = set()
            doc = node.body[0] if node.body else None
            if (
                isinstance(doc, ast.Expr)
                and isinstance(doc.value, ast.Constant)
                and isinstance(doc.value.value, str)
            ):
                lines.update(range(doc.lineno, (doc.end_lineno or doc.lineno) + 1))
            args = node.args
            for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                if a.annotation is not None:
                    for s, e in strings_in(a.annotation):
                        lines.update(range(s, e + 1))
            for d in [*args.defaults, *[d for d in args.kw_defaults if d]]:
                for s, e in strings_in(d):
                    lines.update(range(s, e + 1))
            for dec in decs:
                if isinstance(dec, ast.Call):
                    for kw in dec.keywords:
                        for s, e in strings_in(kw.value):
                            lines.update(range(s, e + 1))
            spans.append({"name": node.name, "kind": "tool", "lines": sorted(lines)})
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if any(("INSTRUCTIONS" in n or "DESCRIPTION" in n) for n in names):
                lines = set(range(node.lineno, (node.end_lineno or node.lineno) + 1))
                spans.append({"name": names[0], "kind": "text", "lines": sorted(lines)})
    return spans


def prepare_work_repo(fork: Path, upstream: str, rev: str, work: Path) -> Path:
    repo = work / "fork.git"
    if not repo.exists():
        work.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", "--quiet", str(repo)], check=True)
    # Fetch only what is needed into private refs; the fork checkout is read only.
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "fetch",
            "--quiet",
            "--force",
            str(fork.resolve()),
            f"{rev}:{FORK_REF}",
        ],
        check=True,
    )
    up = upstream
    if Path(upstream).exists():
        up = str(Path(upstream).resolve())
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "fetch",
            "--quiet",
            "--force",
            up,
            f"refs/heads/main:{UPSTREAM_REF}",
        ],
        check=True,
    )
    return repo


def run(fork: Path, upstream: str, rev: str, work: Path, out_dir: Path, jobs: int) -> dict:
    # A local clone is recorded by the URL it mirrors, never by its path.
    upstream_label = DEFAULT_UPSTREAM if Path(upstream).exists() else upstream
    repo = prepare_work_repo(fork, upstream, rev, work)
    fork_sha = git(repo, "rev-parse", FORK_REF).strip()
    upstream_sha = git(repo, "rev-parse", UPSTREAM_REF).strip()
    base_sha = git(repo, "merge-base", FORK_REF, UPSTREAM_REF).strip()
    his_list = git(
        repo,
        "log",
        "--format=%H%x09%ad%x09%s",
        "--date=short",
        f"{UPSTREAM_REF}..{FORK_REF}",
    ).splitlines()
    his_commits = [
        dict(zip(("sha", "date", "subject"), row.split("\t", 2), strict=True))
        for row in his_list
        if row
    ]
    his = {c["sha"] for c in his_commits}
    behind = git(repo, "rev-list", "--count", f"{FORK_REF}..{UPSTREAM_REF}").strip()

    empty_tree = (
        git(repo, "hash-object", "-t", "tree", "--stdin").strip()
        or "4b825dc642cb6eb9a060e54bf8f69288fbd2fe5d"
    )
    numstat: dict[str, int | None] = {}
    # -z on both: raw path bytes, no C-quoting of non-ASCII names.
    raw = git(repo, "diff", "--numstat", "-z", "--no-renames", empty_tree, fork_sha)
    for row in raw.split("\0"):
        if not row:
            continue
        added, _deleted, path = row.split("\t", 2)
        numstat[path] = None if added == "-" else int(added)
    tree_files = git(repo, "ls-tree", "-r", "--name-only", "-z", fork_sha).split("\0")
    tree_files = [p for p in tree_files if p]
    stray = set(numstat) - set(tree_files)
    if stray:
        raise SystemExit(f"numstat paths not in the tree: {sorted(stray)}")
    for p in tree_files:
        numstat.setdefault(p, 0)  # empty files do not show in numstat
    base_files = set(git(repo, "ls-tree", "-r", "--name-only", "-z", base_sha).split("\0"))

    def work_one(path: str) -> tuple[FileResult, list[BlameLine]]:
        n = numstat[path]
        origin = "upstream file" if path in base_files else "fork-added"
        res = FileResult(
            path=path, category=category(path), origin=origin, binary=n is None, lines=n or 0
        )
        bl: list[BlameLine] = []
        if n:
            bl = blame_file(repo, fork_sha, path)
            owners = []
            up_lines = []
            sources = set()
            for b in bl:
                if b.commit in his:
                    res.his += 1
                    owners.append((b.line, b.commit))
                else:
                    res.upstream += 1
                    up_lines.append(b.line)
                    if is_trivial(b.text):
                        res.upstream_trivial += 1
                    if b.source_path != path:
                        sources.add(b.source_path)
            res.his_blocks = blocks(owners)
            res.upstream_ranges = compress(up_lines)
            res.upstream_sources = sorted(sources)
        else:
            added = git(repo, "log", "--diff-filter=A", "--format=%H", fork_sha, "--", path).split()
            res.added_by = added[-1] if added else None
            res.added_by_his = res.added_by in his
        decide(res)
        return res, bl

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        pairs = list(pool.map(work_one, tree_files))
    results = [r for r, _ in pairs]
    blame_by_path = {r.path: bl for r, bl in pairs}

    # Totals must add up, per file and overall.
    total_lines = sum(n or 0 for n in numstat.values())
    for r in results:
        if not r.binary and r.his + r.upstream != r.lines:
            raise SystemExit(f"line count mismatch in {r.path}: {r.his}+{r.upstream} != {r.lines}")
    assert len(results) == len(tree_files)
    his_total = sum(r.his for r in results)
    up_total = sum(r.upstream for r in results)
    assert his_total + up_total == total_lines, (his_total, up_total, total_lines)

    # MCP tool description text, per tool.
    tools = []
    for r in results:
        if not r.path.endswith(".py") or not r.lines:
            continue
        text = git(repo, "show", f"{fork_sha}:{r.path}")
        owner = {b.line: b.commit for b in blame_by_path[r.path]}
        for span in tool_description_spans(text):
            his_l = [n for n in span["lines"] if owner.get(n) in his]
            up_l = [n for n in span["lines"] if n in owner and owner[n] not in his]
            tools.append(
                {
                    "file": r.path,
                    "name": span["name"],
                    "kind": span["kind"],
                    "lines": len(span["lines"]),
                    "his": len(his_l),
                    "upstream": len(up_l),
                    "his_ranges": compress(his_l),
                    "upstream_ranges": compress(up_l),
                }
            )

    data = {
        "schema": 1,
        "fork": {"ref": rev, "commit": fork_sha},
        "upstream": {
            "url": upstream_label,
            "main": upstream_sha,
            "fork_point": base_sha,
            "fork_behind_upstream": int(behind),
        },
        "blame_flags": BLAME_FLAGS[:-1],
        "his_commits": his_commits,
        "totals": {
            "files": len(results),
            "text_files": sum(1 for r in results if not r.binary),
            "binary_files": sum(1 for r in results if r.binary),
            "lines": total_lines,
            "his": his_total,
            "upstream": up_total,
            "verdicts": {
                v: sum(1 for r in results if r.verdict == v) for v in ("move", "rewrite", "skip")
            },
            "lines_by_verdict": {
                v: {
                    "his": sum(r.his for r in results if r.verdict == v),
                    "upstream": sum(r.upstream for r in results if r.verdict == v),
                }
                for v in ("move", "rewrite", "skip")
            },
        },
        "files": [r.__dict__ for r in sorted(results, key=lambda r: r.path)],
        "tool_descriptions": tools,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "provenance.json").write_text(json.dumps(data, indent=1) + "\n")
    (out_dir / "PROVENANCE.md").write_text(render_md(data))
    return data


def render_md(d: dict) -> str:
    t = d["totals"]
    short = lambda sha: sha[:7]  # noqa: E731
    out = [
        "# Provenance of the searxNcrawl fork",
        "",
        "Generated by `tools/provenance/provenance.py`. Do not edit by hand.",
        "",
        "Which lines of the fork may move into frankenweb. A line is **his** when",
        "the commit that wrote it is only in the fork (`upstream main..fork`).",
        "Every other line is **upstream** and must not be copied.",
        f"Blame flags: `git blame {' '.join(d['blame_flags'])}`, so lines copied in",
        "from other files keep the commit that first wrote them.",
        "",
        f"- Fork commit: `{d['fork']['commit']}` (`{d['fork']['ref']}`)",
        f"- Upstream main: `{d['upstream']['main']}`",
        f"- Fork point: `{d['upstream']['fork_point']}`",
        f"- His commits: {len(d['his_commits'])}; fork is"
        f" {d['upstream']['fork_behind_upstream']} commits behind upstream main",
        "",
        "## Verdicts",
        "",
        "- **move**: every substantive line is his; the file may be ported as is."
        " Trivial upstream lines (blank or punctuation only) are counted apart.",
        "- **rewrite**: port only his lines (ranges in `provenance.json`);"
        " rewrite the rest from a behaviour description.",
        "- **skip**: nothing of his to port (all upstream, or a generated file).",
        "",
        "Origin: `fork-added` means the file did not exist at the fork point;"
        " `upstream file` means it did.",
        "",
        "## Totals",
        "",
        "| | files | lines | his | upstream |",
        "|---|---:|---:|---:|---:|",
    ]
    for v in ("move", "rewrite", "skip"):
        lv = t["lines_by_verdict"][v]
        out.append(
            f"| {v} | {t['verdicts'][v]} | {lv['his'] + lv['upstream']}"
            f" | {lv['his']} | {lv['upstream']} |"
        )
    out.append(f"| **all** | {t['files']} | {t['lines']} | {t['his']} | {t['upstream']} |")
    out += [
        "",
        f"Check: {t['his']} his + {t['upstream']} upstream = {t['lines']} lines,"
        f" the text line count of the fork commit. {t['files']} files"
        f" ({t['text_files']} text, {t['binary_files']} binary).",
        "",
    ]
    cats = ["code", "test", "fixture", "skill", "docs", "config"]
    for cat in cats:
        rows = [f for f in d["files"] if f["category"] == cat]
        if not rows:
            continue
        out += [
            f"## {cat.capitalize()}",
            "",
            "| file | origin | lines | his | upstream | verdict | why |",
            "|---|---|---:|---:|---:|---|---|",
        ]
        for f in rows:
            lines = "binary" if f["binary"] else str(f["lines"])
            out.append(
                f"| `{f['path']}` | {f['origin']} | {lines} | {f['his']}"
                f" | {f['upstream']}"
                f" | {f['verdict']} | {f['reason']} |"
            )
        out.append("")
    if d["tool_descriptions"]:
        out += [
            "## MCP tool descriptions",
            "",
            "Docstrings, argument descriptions and server instructions, per tool.",
            "",
            "| file | tool or text | lines | his | upstream | upstream lines |",
            "|---|---|---:|---:|---:|---|",
        ]
        for tl in d["tool_descriptions"]:
            ranges = (
                ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in tl["upstream_ranges"]) or "-"
            )
            out.append(
                f"| `{tl['file']}` | `{tl['name']}` | {tl['lines']}"
                f" | {tl['his']} | {tl['upstream']} | {ranges} |"
            )
        out.append("")
    out += ["## His commits", "", "| commit | date | subject |", "|---|---|---|"]
    for c in d["his_commits"]:
        subj = c["subject"].replace("|", "\\|")
        out.append(f"| `{short(c['sha'])}` | {c['date']} | {subj} |")
    out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--fork", required=True, type=Path, help="path to the fork checkout (read only)"
    )
    ap.add_argument("--ref", default="main", help="fork ref to read (default main)")
    ap.add_argument(
        "--upstream",
        default=DEFAULT_UPSTREAM,
        help="upstream URL or local clone; its main branch is used",
    )
    ap.add_argument(
        "--work-dir",
        type=Path,
        default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "frankenweb"
        / "provenance",
    )
    ap.add_argument("--out-dir", type=Path, default=Path("docs/provenance"))
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    a = ap.parse_args(argv)
    d = run(a.fork, a.upstream, a.ref, a.work_dir, a.out_dir, a.jobs)
    t = d["totals"]
    print(
        f"{t['files']} files, {t['lines']} lines: his {t['his']},"
        f" upstream {t['upstream']}; verdicts {t['verdicts']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
