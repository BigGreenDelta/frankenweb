"""Small helpers shared by the store, the lockers and the supervisor."""

import hashlib
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

TREE_SKIP = {"__pycache__"}
MARKERS = (".fw-tree", ".fw-complete")


class ToolError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_sha256(root: Path) -> str:
    """Hash of a directory tree: relative paths, file bytes, symlink targets, exec bits."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in TREE_SKIP)
        rel_dir = Path(dirpath).relative_to(root)
        for name in sorted(filenames + [d for d in dirnames if Path(dirpath, d).is_symlink()]):
            if rel_dir == Path(".") and name in MARKERS:
                continue
            p = Path(dirpath, name)
            rel = (rel_dir / name).as_posix()
            if p.is_symlink():
                h.update(f"L {rel} {os.readlink(p)}\n".encode())
            elif p.is_file():
                mode = "x" if os.access(p, os.X_OK) else "-"
                h.update(f"F {rel} {mode} {sha256_file(p)}\n".encode())
    return h.hexdigest()


def run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    what: str = "",
) -> str:
    """Run a native tool; raise ToolError with its stderr tail on failure."""
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    done = subprocess.run(
        list(argv), cwd=cwd, env=full_env, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    if done.returncode:
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-15:])
        raise ToolError(f"{what or argv[0]} failed (exit {done.returncode}):\n{tail}")
    return done.stdout


def atomic_write(path: Path, data: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    if isinstance(data, str):
        tmp.write_text(data)
    else:
        tmp.write_bytes(data)
    os.replace(tmp, path)
