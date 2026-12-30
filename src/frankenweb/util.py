"""Small helpers shared by the store, the lockers and the supervisor."""

import hashlib
import os
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from itertools import chain, islice
from pathlib import Path

MARKERS = (".fw-tree", ".fw-complete")


class ToolError(RuntimeError):
    pass


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree_entries(root: Path, skip: frozenset[str]) -> Iterator[tuple[str, str]]:
    """Path and relative path of every file and symlink that counts, in hash order."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # A skipped name is left out only as a real directory: a symlink by that name
        # is still hashed (it could point anywhere).
        links = {d for d in dirnames if os.path.islink(os.path.join(dirpath, d))}
        dirnames[:] = sorted(d for d in dirnames if d not in skip or d in links)
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for name in sorted([*filenames, *links]):
            if rel_dir != ".":
                yield os.path.join(dirpath, name), f"{rel_dir}/{name}"
            elif name not in MARKERS:
                yield os.path.join(dirpath, name), name


def _tree_line(entry: tuple[str, str]) -> bytes:
    path, rel = entry
    if os.path.islink(path):
        return f"L {rel} {os.readlink(path)}\n".encode()
    if os.path.isfile(path):
        mode = "x" if os.access(path, os.X_OK) else "-"
        return f"F {rel} {mode} {sha256_file(path)}\n".encode()
    return b""


def tree_hashes(roots: Sequence[Path], skip: frozenset[str] = frozenset()) -> list[str]:
    """`tree_sha256` of each root, all in one pool of a thread per CPU we may use.

    Reading and hashing release the GIL. Lines join in walk order, whichever thread
    finishes first, so the hashes do not depend on the number of threads."""
    trees = [list(_tree_entries(root, skip)) for root in roots]
    out = []
    with ThreadPoolExecutor(os.process_cpu_count() or 1) as pool:
        lines = pool.map(_tree_line, chain.from_iterable(trees))
        for tree in trees:
            h = hashlib.sha256()
            for line in islice(lines, len(tree)):
                h.update(line)
            out.append(h.hexdigest())
    return out


def tree_sha256(root: Path, skip: frozenset[str] = frozenset()) -> str:
    """Hash of a directory tree: relative paths, file bytes, symlink targets, exec bits.

    Bytecode caches count: a planted .pyc changes the hash. `skip` names directories
    to leave out (the interpreter's own __pycache__, which the core never reads)."""
    return tree_hashes([root], skip)[0]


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
    """Write, fsync, rename, fsync the directory: a power loss leaves old or new, never empty."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    raw = data.encode() if isinstance(data, str) else data
    with tmp.open("wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
