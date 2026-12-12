#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Copy detector: fail when frankenweb holds upstream code or text.

Compares the target tree (frankenweb) with the upstream searxNcrawl source
with two detectors. Exit 0 when nothing matches, 1 when something does,
2 on a usage or fetch error.

Line detector, every text file:
    A run of ``min_lines`` or more consecutive substantive lines that also
    appears, in the same order, in an upstream file. Lines are compared with
    all whitespace removed and single quotes turned into double quotes, so
    re-indented, re-spaced and quote-swapped copies still match. Left out of
    the windows on both sides: blank and punctuation-only lines, very short
    lines, plain import lines, and comment-only lines (``#`` or ``//``;
    not in Markdown, where ``#`` starts a heading).

Token detector, Python files:
    A run of ``min_tokens`` or more consecutive tokens that also appears in
    an upstream Python file. The token stream drops comments, docstrings,
    line breaks and indentation, so reformatting and interleaved comments do
    not hide a copy. Every identifier becomes one placeholder, so renames do
    not hide it either. String literals keep their text, with the quote
    style and prefixes removed and adjacent literals joined. Magic trailing
    commas are dropped.

Text that is not UTF-8 is read as UTF-16 (with a BOM or when it decodes
cleanly) or as Latin-1, so a re-encoded copy is still compared.

Exclusions in ``copycheck.toml`` apply to the upstream side only: an
excluded upstream file (licence text, lockfiles) is never indexed, so a
target file cannot hide from the check by its name. ``target_exclude``
exists for a proven false positive and should stay empty.

Usage (``copycheck`` is the shell entry point next to this file)::

    tools/provenance/copycheck                   # sources from copycheck.toml
    tools/provenance/copycheck --upstream DIR    # a local upstream tree
    tools/provenance/copycheck --upstream git:URL@REF --min-lines 8

The plan names jscpd for this guard. This stdlib detector does the same
job (window match against the pinned upstream source, token based for
Python) without a Node toolchain in the Python CI.
"""

from __future__ import annotations

import argparse
import builtins
import hashlib
import json
import keyword
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import asdict, dataclass
from fnmatch import fnmatch
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "copycheck.toml"
SKIP_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".tox",
    "dist",
    "build",
}
PY_SUFFIXES = (".py", ".pyi")
PROSE_SUFFIXES = (".md", ".markdown", ".rst", ".txt")
IMPORT_RE = re.compile(r"^(from\s+\S+\s+)?import\s")
MIN_ALNUM = 4
DEFAULT_MIN_LINES = 6
DEFAULT_MIN_TOKENS = 50

# ---------------------------------------------------------------- reading


def decode(raw: bytes) -> str | None:
    """Text of a file, or None for a binary file."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\0" in raw[:8192]:
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                text = raw.decode(enc)
            except UnicodeDecodeError:
                continue
            sample = text[:4096]
            printable = sum(ch.isprintable() or ch in "\n\r\t" for ch in sample)
            if sample and printable / len(sample) > 0.97:
                return text
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def read_text(path: Path) -> str | None:
    try:
        return decode(path.read_bytes())
    except OSError:
        return None


# ---------------------------------------------------------------- units

# A unit is (line number, comparable text). Windows run over units.
Unit = tuple[int, str]


def normalise_line(line: str, prose: bool) -> str | None:
    """Comparable form of one line, or None when it does not count."""
    if IMPORT_RE.match(line.strip()):
        return None
    s = "".join(line.split()).replace("'", '"')
    if sum(ch.isalnum() for ch in s) < MIN_ALNUM:
        return None
    if not prose and s.startswith(("#", "//")):
        return None
    return s


def line_units(text: str, rel: str) -> list[Unit]:
    prose = rel.lower().endswith(PROSE_SUFFIXES)
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        norm = normalise_line(line, prose)
        if norm is not None:
            out.append((n, norm))
    return out


TOKEN_RE = re.compile(
    r"""
    (?P<comment>\#[^\n]*)
  | (?P<string>(?:[rRbBuUfFtT]{1,2})?(?:\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''
        |"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'))
  | (?P<number>(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?\d+)?[jJ]?|0[xXoObB][\da-fA-F_]+)
  | (?P<name>[^\W\d]\w*)
  | (?P<nl>\n)
  | (?P<ws>[ \t\r\f\\]+)
  | (?P<op>\*\*=?|//=?|>>=?|<<=?|->|:=|\.\.\.|[!=<>]=|[-+*/%&|^@]=|[^\s\w])
    """,
    re.VERBOSE,
)
CLOSERS = {")", "]", "}"}
# Names kept as written: builtins and common typing names carry structure
# (a field typed str is not one typed int); every other name is a placeholder.
KEPT_NAMES = frozenset(dir(builtins)) | {
    "self",
    "cls",
    "Any",
    "Optional",
    "Union",
    "List",
    "Dict",
    "Tuple",
    "Set",
    "Callable",
    "Iterable",
    "Iterator",
    "Sequence",
    "Mapping",
    "Literal",
    "Annotated",
}
STRING_PREFIX_RE = re.compile(r"^[rRbBuUfFtT]{0,2}")


def string_body(tok: str) -> str:
    body = STRING_PREFIX_RE.sub("", tok)
    q = 3 if body[:3] in ('"""', "'''") else 1
    body = body[q:-q] if len(body) >= 2 * q else body
    return body.replace("\\'", '"').replace('\\"', '"').replace("'", '"')


def python_units(text: str) -> list[Unit]:
    """Normalised token stream of Python source; robust on broken code."""
    raw: list[tuple[str, str, int, bool]] = []  # kind, text, line, first on its line
    line = 1
    at_line_start = True
    for m in TOKEN_RE.finditer(text):
        kind = m.lastgroup or "op"
        tok = m.group()
        if kind == "nl":
            line += 1
            at_line_start = True
            continue
        if kind == "ws":
            continue
        if kind != "comment":
            raw.append((kind, tok, line, at_line_start))
            at_line_start = False
        line += tok.count("\n")
    out: list[Unit] = []
    i = 0
    while i < len(raw):
        kind, tok, ln, first = raw[i]
        if kind == "string":
            prev = raw[i - 1][1] if i else None
            j = i
            body = []
            while j < len(raw) and raw[j][0] == "string":
                body.append(string_body(raw[j][1]))
                j += 1
            next_on_new_line = j >= len(raw) or raw[j][3]
            if first and next_on_new_line and prev in (None, ":"):
                i = j  # a docstring
                continue
            out.append((ln, "S" + "".join(body)))
            i = j
            continue
        if kind == "name":
            out.append((ln, tok if keyword.iskeyword(tok) or tok in KEPT_NAMES else "N"))
        elif kind == "op" and tok == "," and i + 1 < len(raw) and raw[i + 1][1] in CLOSERS:
            pass  # magic trailing comma
        else:
            out.append((ln, tok))
        i += 1
    return out


# ---------------------------------------------------------------- matching


@dataclass(frozen=True)
class Loc:
    path: str
    start: int
    end: int


@dataclass(frozen=True)
class Match:
    detector: str
    target: Loc
    upstream: Loc
    size: int


def unit_hashes(units: list[Unit]) -> list[int]:
    return [
        int.from_bytes(hashlib.blake2b(text.encode(), digest_size=8).digest()) for _, text in units
    ]


def windows(units: list[Unit], n: int) -> list[int]:
    """One key per window of n units; every window, the last one included."""
    hs = unit_hashes(units)
    return [hash(tuple(hs[i : i + n])) for i in range(len(hs) - n + 1)]


class Index:
    def __init__(self, detector: str, n: int) -> None:
        self.detector = detector
        self.n = n
        self.keys: dict[int, Loc] = {}

    def add(self, label: str, units: list[Unit]) -> None:
        n = self.n
        for i, key in enumerate(windows(units, n)):
            if key not in self.keys:
                self.keys[key] = Loc(label, units[i][0], units[i + n - 1][0])

    def scan(self, rel: str, units: list[Unit]) -> list[Match]:
        n = self.n
        hits = [self.keys.get(k) for k in windows(units, n)]
        out: list[Match] = []
        i = 0
        while i < len(hits):
            first = hits[i]
            if first is None:
                i += 1
                continue
            j = i
            while j + 1 < len(hits) and hits[j + 1] is not None:
                j += 1
            last = hits[j]
            assert last is not None
            end_up = last.end if last.path == first.path else first.end
            out.append(
                Match(
                    detector=self.detector,
                    target=Loc(rel, units[i][0], units[j + n - 1][0]),
                    upstream=Loc(first.path, first.start, end_up),
                    size=j - i + n,
                )
            )
            i = j + 1
        return out


def excluded(rel: str, patterns: list[str]) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(fnmatch(rel, p) or fnmatch(name, p) for p in patterns)


def list_files(root: Path) -> list[str]:
    """Tracked and untracked files when root is a git work tree, else a plain walk."""
    if (root / ".git").exists():
        out = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if out.returncode == 0:
            return sorted(
                {p for p in out.stdout.decode().split("\0") if p and (root / p).is_file()}
            )
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            files.append(str((Path(dirpath) / f).relative_to(root)))
    return sorted(files)


def build_indexes(
    roots: list[tuple[str, Path]], min_lines: int, min_tokens: int, exclude: list[str]
) -> tuple[Index, Index]:
    lines = Index("lines", min_lines)
    tokens = Index("tokens", min_tokens)
    for label, root in roots:
        for rel in list_files(root):
            if excluded(rel, exclude):
                continue
            text = read_text(root / rel)
            if text is None:
                continue
            name = f"{label}:{rel}"
            lines.add(name, line_units(text, rel))
            if rel.endswith(PY_SUFFIXES):
                tokens.add(name, python_units(text))
    return lines, tokens


def scan_tree(target: Path, lines: Index, tokens: Index, exclude: list[str]) -> list[Match]:
    matches: list[Match] = []
    for rel in list_files(target):
        if excluded(rel, exclude):
            continue
        text = read_text(target / rel)
        if text is None:
            continue
        matches += lines.scan(rel, line_units(text, rel))
        if rel.endswith(PY_SUFFIXES):
            matches += tokens.scan(rel, python_units(text))
    return matches


# ---------------------------------------------------------------- sources


def cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "frankenweb" / "copycheck"


def fetch_git(url: str, ref: str) -> Path:
    """Check out url@ref into the cache once and return its directory."""
    key = hashlib.sha256(f"{url}@{ref}".encode()).hexdigest()[:16]
    dest = cache_dir() / key
    if (dest / ".copycheck-done").exists():
        return dest
    dest.mkdir(parents=True, exist_ok=True)

    def g(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "-C", str(dest), *args],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )

    if not (dest / ".git").exists():
        g("init", "--quiet")
    if g("fetch", "--quiet", "--depth", "1", url, ref).returncode != 0:
        full = g(
            "fetch", "--quiet", url, "+refs/heads/*:refs/remotes/src/*", "+refs/tags/*:refs/tags/*"
        )
        if full.returncode != 0:
            raise SystemExit(f"copycheck: cannot fetch {url}: {full.stderr.decode().strip()}")
        target = ref
    else:
        target = "FETCH_HEAD"
    co = g("checkout", "--quiet", "--force", "--detach", target)
    if co.returncode != 0:
        raise SystemExit(f"copycheck: cannot check out {ref}: {co.stderr.decode().strip()}")
    (dest / ".copycheck-done").write_text(f"{url}@{ref}\n")
    return dest


def resolve_source(spec: str) -> tuple[str, Path]:
    """'DIR' or 'git:URL@REF' -> (label, directory)."""
    if spec.startswith("git:"):
        url, sep, ref = spec[4:].rpartition("@")
        if not sep or not url:
            raise SystemExit(f"copycheck: want git:URL@REF, got {spec!r}")
        return f"{Path(url).name.removesuffix('.git')}@{ref[:12]}", fetch_git(url, ref)
    path = Path(spec)
    if not path.is_dir():
        raise SystemExit(f"copycheck: upstream {spec!r} is not a directory")
    return path.name or "upstream", path


def load_config(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


# ---------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fail on upstream copies.")
    ap.add_argument(
        "--target", type=Path, default=Path.cwd(), help="tree to check (default: current directory)"
    )
    ap.add_argument(
        "--upstream",
        action="append",
        default=None,
        help="upstream source: a directory or git:URL@REF; repeatable."
        " Default: the [[upstream]] entries of the config",
    )
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--min-lines", type=int, default=None, help="shortest line run that counts")
    ap.add_argument(
        "--min-tokens", type=int, default=None, help="shortest Python token run that counts"
    )
    ap.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="extra upstream glob to leave out of the index; repeatable",
    )
    ap.add_argument("--json", action="store_true", help="print matches as JSON")
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    min_lines = (
        a.min_lines if a.min_lines is not None else int(cfg.get("min_lines", DEFAULT_MIN_LINES))
    )
    min_tokens = (
        a.min_tokens if a.min_tokens is not None else int(cfg.get("min_tokens", DEFAULT_MIN_TOKENS))
    )
    if min_lines < 2 or min_tokens < 10:
        print("copycheck: --min-lines must be 2+ and --min-tokens 10+", file=sys.stderr)
        return 2
    exclude = list(cfg.get("exclude", [])) + a.exclude
    target_exclude = list(cfg.get("target_exclude", []))
    specs = a.upstream or [f"git:{u['url']}@{u['ref']}" for u in cfg.get("upstream", [])]
    if not specs:
        print("copycheck: no upstream source given", file=sys.stderr)
        return 2
    try:
        roots = [resolve_source(s) for s in specs]
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2

    lines, tokens = build_indexes(roots, min_lines, min_tokens, exclude)
    matches = scan_tree(a.target.resolve(), lines, tokens, target_exclude)
    if a.json:
        print(json.dumps([asdict(m) for m in matches], indent=1))
    else:
        for m in matches:
            unit = "lines" if m.detector == "lines" else "tokens"
            print(
                f"{m.target.path}:{m.target.start}-{m.target.end}: {m.size} {unit}"
                f" match {m.upstream.path}:{m.upstream.start}-{m.upstream.end}"
            )
        state = "red" if matches else "green"
        print(
            f"copycheck {state}: {len(matches)} upstream runs"
            f" ({min_lines}+ lines or {min_tokens}+ Python tokens;"
            f" {len(roots)} upstream sources, {len(lines.keys)} line and"
            f" {len(tokens.keys)} token windows)"
        )
    return 1 if matches else 0


if __name__ == "__main__":
    sys.exit(main())
