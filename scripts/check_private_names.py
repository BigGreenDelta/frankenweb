"""Fail when text names one of the owner's private projects.

The names themselves must not appear in this public repo, so only their
sha256 hashes are kept here. Every substring of the right length is hashed
and compared, which also catches names inside identifiers and paths.

    uv run python scripts/check_private_names.py            # tracked files
    git log -p origin/main..HEAD | uv run python scripts/check_private_names.py -
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

# length -> sha256 of the lowercased name
HASHES: dict[int, set[str]] = {
    3: {"035657499badccd4fb2f726033d44df41affc012a96763d11026b3c191afe174"},
    7: {"e841114084e394e751751ff5a7c370268d83c0d19918357e39ec79e9fb78686b"},
    9: {"8e4bc0bc785821f8c1edbeed9d9640895be19eb674eeda6559963215e13e73c4"},
    10: {"9dcdc46272fa51c57405e960e443f3f33456840c0079f5b9dc918787b7fc2209"},
    12: {"35d6b8ed7d6f2136d326f14a85d322964e1ce2429e5c579898f6af82f6595aa3"},
}


def hits(text: str, hashes: dict[int, set[str]] = HASHES) -> list[tuple[int, int]]:
    """(line number, column) of every match, 1-based."""
    found = []
    for lineno, line in enumerate(text.lower().splitlines(), 1):
        for size, wanted in hashes.items():
            for col in range(len(line) - size + 1):
                if hashlib.sha256(line[col : col + size].encode()).hexdigest() in wanted:
                    found.append((lineno, col + 1))
    return found


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], capture_output=True, check=True).stdout
    return [Path(p) for p in out.decode().split("\0") if p]


def main(argv: list[str]) -> int:
    bad = 0
    if argv[1:] == ["-"]:
        sources = [("<stdin>", sys.stdin.read())]
    else:
        files = [Path(a) for a in argv[1:]] or tracked_files()
        sources = []
        for f in files:
            try:
                sources.append((str(f), f.read_text(errors="replace")))
            except (IsADirectoryError, FileNotFoundError):
                continue
    for name, text in sources:
        for line, col in hits(name.lower() + "\n" + text):
            # line 1 is the file name itself
            where = f"{name} (path)" if line == 1 else f"{name}:{line - 1}:{col}"
            print(f"private project name at {where}", file=sys.stderr)
            bad += 1
    if bad:
        print(f"{bad} private name hit(s); rename before pushing", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
