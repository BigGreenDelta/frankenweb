"""PyPI engines: one uv project per group, uv.lock is the native lock.

The core group is the frankenweb project itself; its venv also gets the core
wheel. Other groups get a generated pyproject.toml from the merged config.
Venvs land in the store under the hash of their uv.lock (plus the core wheel),
are built in a temporary directory and renamed into place, so a running
generation's venv is never touched.

Every venv is built from fresh downloads (`--no-cache`), as copies: nothing a build
installs comes from the uv cache, so an edit to the cache (or, with hardlinks, to a
venv sharing its inodes) never reaches a venv. The cost: each build downloads its
wheels again (a few hundred MB for the core group) and needs the network. uv unpacks
into a temporary directory inside the store (TMPDIR), not the container's /tmp.
"""

import os
import re
import shutil
import stat
import time
import tomllib
from pathlib import Path

from ..config import Config, EngineSpec
from ..util import ToolError, run, sha256_bytes, sha256_file, tree_sha256

PYTHON = "3.14.10"  # the interpreter every generation venv uses; also in deploy/Containerfile
EXCLUDE_NEWER = "2026-12-12T00:00:00Z"


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.split("[")[0]).lower()


def pin(spec: EngineSpec) -> str:
    version = str(spec.table["version"])
    return spec.table["package"] + (version if version[:1] in "=<>~!" else f"=={version}")


def locked_versions(uv_lock: Path) -> dict[str, str]:
    with uv_lock.open("rb") as f:
        data = tomllib.load(f)
    return {norm(p["name"]): p.get("version", "") for p in data.get("package", [])}


def _uv_env(store: Path | None = None) -> dict[str, str]:
    env = {"UV_NO_PROGRESS": "1"}
    if store is not None:
        env["UV_CACHE_DIR"] = str(store / "uv-cache")
        env["UV_PYTHON_INSTALL_DIR"] = str(store / "python")
        env["UV_LINK_MODE"] = "copy"
        env["UV_PYTHON_PREFERENCE"] = "only-managed"
        # --no-cache unpacks every wheel into a temporary cache: keep it on the store
        # volume, not in the container's /tmp.
        env["TMPDIR"] = str(store_tmp(store))
    return env


def store_tmp(store: Path) -> Path:
    """<store>/tmp as a plain 0700 directory. A symlink or a file there is removed,
    never followed: a link would send uv's files (and our chmod) outside the store."""
    tmp = store / "tmp"
    if tmp.is_symlink() or (tmp.exists() and not tmp.is_dir()):
        tmp.unlink()
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    if tmp.is_symlink() or not tmp.is_dir():
        raise ToolError(f"{tmp} is not a plain directory")
    tmp.chmod(0o700)  # also an existing one: uv's temp tree is ours alone
    return tmp


def _install_python(store: Path, reinstall: bool) -> None:
    run(
        ["uv", "python", "install", "--no-bin", *(["--reinstall"] if reinstall else []), PYTHON],
        env=_uv_env(store),
        what=f"uv python install {PYTHON}",
    )


def _python_installs(store: Path) -> list[Path]:
    return [
        d
        for d in (store / "python").glob(f"cpython-{PYTHON}-*")
        if d.is_dir() and not d.is_symlink()
    ]


def purge_bytecode(py: Path) -> None:
    """Remove the interpreter's own bytecode caches.

    They are not part of its tree hash, and uv runs the interpreter during sync
    without any pycache prefix, so a planted .pyc there would run. Removed before
    any run from the store interpreter. A __pycache__ that is a symlink or a file
    (it would point outside the purge and the hash) is unlinked."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(py, followlinks=False):
        for name in [*dirnames, *filenames]:
            if name == "__pycache__":
                found.append(Path(dirpath, name))
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
    for d in found:
        if d.is_symlink() or not d.is_dir():
            d.unlink()
        else:
            shutil.rmtree(d)


def python_marker(py: Path) -> Path:
    return py.parent / f".{py.name}.fw-tree"


def python_dir(store: Path) -> Path:
    """The pinned interpreter, installed into the store (never a moving minor link).

    Its tree hash is kept in a marker beside it and checked before uv touches it. An
    install that matches is used as is; one that changed since it was recorded (or
    has no marker yet) is deleted and installed again, so a sync never records a
    changed interpreter as good and never runs one. Bytecode caches are removed
    first: they are outside the hash, and uv runs the interpreter during sync."""
    found = _python_installs(store)
    for d in found:
        purge_bytecode(d)
    if len(found) == 1:
        marker = python_marker(found[0])
        if marker.is_file() and marker.read_text().strip() == python_tree(found[0]):
            return found[0]
    for d in found:
        python_marker(d).unlink(missing_ok=True)
        shutil.rmtree(d)
    _install_python(store, reinstall=bool(found))
    dirs = _python_installs(store)
    if len(dirs) != 1:
        raise ToolError(f"expected one cpython-{PYTHON} install in the store, found {len(dirs)}")
    py = dirs[0]
    purge_bytecode(py)
    python_marker(py).write_text(python_tree(py) + "\n")
    return py


def python_tree(py: Path) -> str:
    # The core runs with PYTHONPYCACHEPREFIX, so it never reads the interpreter's own
    # __pycache__; leave it out of the hash (python_dir removes it before uv runs).
    return tree_sha256(py, skip=frozenset({"__pycache__"}))


def link_ok(venv: Path, py: Path) -> bool:
    """The venv's interpreter must be the pinned install in the store."""
    try:
        return os.readlink(venv / "bin" / "python").startswith(str(py) + "/")
    except OSError:
        return False


def check_link(venv: Path, py: Path) -> None:
    if not link_ok(venv, py):
        raise ToolError(f"{venv}: bin/python is not the pinned interpreter {py}")


def quarantine(path: Path) -> None:
    """Move a tree that changed after sync out of the way (kept for inspection)."""
    stamp = f"{int(time.time())}-{os.getpid()}-{time.monotonic_ns()}"
    path.rename(path.with_name(f".bad-{path.name}-{stamp}"))


def lock_project(project: Path) -> None:
    run(["uv", "lock", "--project", str(project)], env=_uv_env(), what=f"uv lock {project.name}")


def core_project_for_local(cfg: Config, base: Config, defaults: Path, local: Path) -> Path:
    """The core group's project: the repo's, or a local copy when he moved a core pin."""
    changed = {}
    for s in cfg.specs():
        if s.kind != "pypi" or s.group != "core":
            continue
        try:
            b = base.spec(s.id)
            same = (b.table.get("package"), b.table.get("version")) == (
                s.table.get("package"),
                s.table.get("version"),
            )
        except KeyError:
            same = False
        if not same:
            changed[norm(s.table["package"])] = pin(s)
    target = local / "groups" / "core"
    if not changed:
        if target.exists():
            shutil.rmtree(target)
        return defaults
    target.mkdir(parents=True, exist_ok=True)
    text = (defaults / "pyproject.toml").read_text()
    # The version comes from a source file that this copy does not have.
    text = re.sub(r'^dynamic = \["version"\].*$', 'version = "0"', text, flags=re.M)
    deps_block = re.search(r"^dependencies = \[\n(.*?)^\]", text, re.S | re.M)
    if not deps_block:
        raise RuntimeError("pyproject.toml has no dependencies block")
    lines = []
    seen = set()
    for line in deps_block.group(1).splitlines():
        m = re.match(r'\s*"([^"]+)"', line)
        if m:
            name = norm(re.split(r"[=<>~!; ]", m.group(1))[0])
            if name in changed:
                lines.append(f'    "{changed[name]}",')
                seen.add(name)
                continue
        lines.append(line)
    lines += [f'    "{v}",' for k, v in changed.items() if k not in seen]
    new = text[: deps_block.start(1)] + "\n".join(lines) + "\n" + text[deps_block.end(1) :]
    (target / "pyproject.toml").write_text(new)
    for extra in ("README.md", "LICENSE"):
        if (defaults / extra).exists():
            shutil.copy2(defaults / extra, target / extra)
    lock_project(target)
    return target


def write_group_project(group: str, specs: list[EngineSpec], target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    deps = "\n".join(f'    "{pin(s)}",' for s in specs)
    # Dependencies an engine works without (its `exclude` key), left out of the venv.
    excluded = sorted({norm(n) for s in specs for n in s.table.get("exclude", ())})
    exclude = "".join(f'    "{n}",\n' for n in excluded)
    (target / "pyproject.toml").write_text(
        "# generated by fw engines lock from the merged engines config (do not edit)\n"
        f'[project]\nname = "fw-group-{group}"\nversion = "0"\n'
        f'requires-python = "=={PYTHON}.*"\ndependencies = [\n{deps}\n]\n\n'
        f'[tool.uv]\npackage = false\nexclude-newer = "{EXCLUDE_NEWER}"\n'
        + (f"exclude-dependencies = [\n{exclude}]\n" if excluded else "")
    )
    lock_project(target)
    return target


def python_version(uv_lock: Path) -> str:
    with uv_lock.open("rb") as f:
        data = tomllib.load(f)
    return data.get("requires-python", "")


def venv_key(project: Path, wheel: Path | None) -> str:
    parts = sha256_file(project / "uv.lock") + (sha256_file(wheel) if wheel else "")
    return sha256_bytes(parts.encode())[:16]


def sync_group(
    store: Path,
    group: str,
    project: Path,
    wheel: Path | None,
    *,
    verified_python: Path | None = None,
) -> tuple[Path, str]:
    """Build (or reuse) the group's venv. Returns its path and tree hash.

    A reused venv is rehashed: one that changed since it was built, or that still
    shares files with the uv cache (built with hardlinks by an older fw), is
    quarantined and built again."""
    key = venv_key(project, wheel)
    dest = store / "engines" / f"group-{group}" / key
    py = verified_python or python_dir(store)
    if (dest / ".fw-complete").is_file():
        recorded = (dest / ".fw-tree").read_text().strip()
        if tree_sha256(dest) == recorded and link_ok(dest, py) and not shares_inodes(dest):
            return dest, recorded
    if dest.exists():
        if verified_python is not None:
            raise ToolError("staging cannot repair a virtual environment")
        quarantine(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{key}.tmp-{os.getpid()}")
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        _build_venv(store, group, project, wheel, tmp, py)
        tree = tree_sha256(tmp)
        (tmp / ".fw-tree").write_text(tree + "\n")
        (tmp / ".fw-complete").write_text("")
        os.rename(tmp, dest)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    return dest, tree


def shares_inodes(tree: Path) -> bool:
    """Any regular file with another hard link (the uv cache, another venv)?"""
    for dirpath, _dirs, files in os.walk(tree, followlinks=False):
        for name in files:
            st = os.lstat(os.path.join(dirpath, name))
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                return True
    return False


def _build_venv(
    store: Path,
    group: str,
    project: Path,
    wheel: Path | None,
    tmp: Path,
    py: Path,
) -> None:
    env = _uv_env(store)
    no_cache = ["--no-cache"]  # never install from the uv cache (see the module docstring)
    run(
        ["uv", "venv", "--relocatable", "--python", PYTHON, "--no-project", str(tmp)],
        env=env,
        what="uv venv",
    )
    check_link(tmp, py)
    reqs = run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-header",
            "--format",
            "requirements-txt",
            "--project",
            str(project),
        ],
        env=env,
        what=f"uv export {group}",
    )
    (tmp / "fw-requirements.txt").write_text(reqs)
    run(
        [
            "uv",
            "pip",
            "sync",
            *no_cache,
            "--require-hashes",
            "--python",
            str(tmp / "bin" / "python"),
            str(tmp / "fw-requirements.txt"),
        ],
        env=env,
        what=f"uv pip sync {group}",
    )
    if wheel is not None:
        run(
            [
                "uv",
                "pip",
                "install",
                *no_cache,
                "--no-deps",
                "--python",
                str(tmp / "bin" / "python"),
                str(wheel),
            ],
            env=env,
            what="install core wheel",
        )
