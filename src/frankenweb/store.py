"""The store volume: engine trees, generations and the live pointer.

    <store>/engines/<id or group>/<pinhash>/   venvs and unpacked trees, never replaced
    <store>/mise/ uv-cache/ python/             native tools' own data
    <store>/tmp/                                uv's temporary files during a sync
    <store>/cas/sha256/ab/abcd...               raw artifacts (the core wheel)
    <store>/browsers/<key>/                     Playwright and Patchright revisions
                                                (PLAYWRIGHT_BROWSERS_PATH; kinds/browsers)
    <store>/op/<version>/op                     the 1Password CLI, only when Connect is
                                                on (optool; the launcher fetches it)
    <store>/gen/<genid>/                        lock copy + resolved.json
    <store>/current, <store>/previous           one genid each, replaced atomically

A generation is the lock in use plus the core wheel. Its id is a hash of both.
Sync builds into fresh directories and never changes a generation that still
verifies; `use` flips the pointer. A generation whose trees changed after sync
(tampering, a stray write) is rebuilt in place by the next sync, the live one
included: the changed tree is moved aside as .bad-<key>-<time> (kept for
inspection until gc), and a running core keeps its open files until it is
restarted (`fw engines use <genid>`). The pinned interpreter keeps its tree hash in a
marker beside it; sync reinstalls it when it changed.

What verify resists: accidental changes and naive tampering. Every anchor (resolved.json,
the .fw-tree markers) lives in the store, so whoever can write the store can also rewrite
the markers, and the next sync then records the change as good. An anchor outside the
store (tree hashes in engines.lock) needs reproducible installs and is left for later.
"""

import contextlib
import fcntl
import json
import os
import shutil
import subprocess
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import lock as lock_mod
from . import optool
from .config import BROWSER_PACKAGES, Config
from .kinds import browsers, cargo, github_release, pypi
from .paths import Paths
from .util import atomic_write, sha256_bytes, sha256_file, tree_sha256


class StoreError(RuntimeError):
    pass


@contextlib.contextmanager
def locked(paths: Paths) -> Generator[None]:
    """One sync, gc or use at a time: a gc must not delete a venv a sync just built."""
    paths.store.mkdir(parents=True, exist_ok=True)
    with (paths.store / ".lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def plain_dir(p: Path) -> bool:
    """A real directory, not a symlink to one. Nothing under the store is walked
    through a link: sync, gc and clean-up would write or delete in its target."""
    return not p.is_symlink() and p.is_dir()


# Directories the store writes into or deletes from. <store>/tmp is handled by
# pypi.store_tmp (a link there is removed and the directory made again).
STORE_DIRS = (
    "gen",
    "engines",
    "browsers",
    "python",
    "mise",
    "mise-cache",
    "mise-state",
    "uv-cache",
    "cas",
    "build",
    "op",
)


def check_dirs(paths: Paths) -> None:
    """Refuse a store whose working directories are links (or files).

    sync and gc write into and delete from these directories. Through a link they
    would act on its target: another disk, or a shared Playwright cache whose
    browsers gc would delete. To keep the store elsewhere, point FW_STORE (or the
    volume) at it; the store root itself may be a link."""
    dirs = [paths.store / name for name in STORE_DIRS]
    if plain_dir(paths.engines_dir):
        dirs += list(paths.engines_dir.glob("group-*"))
    for d in dirs:
        if d.is_symlink() or (d.exists() and not d.is_dir()):
            kind = "a symlink" if d.is_symlink() else "not a directory"
            raise StoreError(
                f"{d} is {kind}; the store never follows links under it. Move it out of "
                "the way, or point FW_STORE at the other disk instead"
            )


def clean_stale_tmp(paths: Paths) -> list[str]:
    """Remove .<name>.tmp-<pid> and .<name>.old-<pid> directories left by a sync that died."""
    removed = []
    tmp = paths.store / "tmp"  # uv's temporary files: nothing runs while we hold the lock
    if tmp.is_symlink() or (tmp.exists() and not tmp.is_dir()):
        tmp.unlink()  # never follow a link: its target is not ours to empty
        removed.append("tmp")
    elif tmp.is_dir():
        for d in tmp.iterdir():
            if d.is_dir() and not d.is_symlink():
                shutil.rmtree(d, ignore_errors=True)
            else:
                d.unlink(missing_ok=True)
            removed.append(str(d.relative_to(paths.store)))
    roots = [paths.gen_dir, paths.store / "browsers"]
    if plain_dir(paths.engines_dir):
        roots += list(paths.engines_dir.glob("group-*"))
    for root in roots:
        if not plain_dir(root):
            continue  # a link is never walked: its target is not ours to clean
        for d in [*root.glob(".*.tmp-*"), *root.glob(".*.old-*")]:
            pid = d.name.rsplit("-", 1)[-1]
            if pid.isdigit() and not _pid_alive(int(pid)):
                shutil.rmtree(d, ignore_errors=True)
                removed.append(str(d.relative_to(paths.store)))
    return removed


# --- core wheel ------------------------------------------------------------------


def core_wheel(paths: Paths) -> Path:
    """The core wheel, copied into the content-addressed store.

    The image ships it in <defaults>/dist. From a checkout it is built with uv.
    """
    dist = paths.defaults / "dist"
    wheels = sorted(dist.glob("frankenweb-*.whl")) if dist.is_dir() else []
    if not wheels:
        if not (paths.defaults / "src" / "frankenweb").is_dir():
            raise StoreError(f"no core wheel in {dist} and no source to build one")
        out = paths.store / "build"
        if out.exists():
            shutil.rmtree(out)
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(out), str(paths.defaults)],
            check=True,
            capture_output=True,
            env={**os.environ, "SOURCE_DATE_EPOCH": "1765497600"},
        )
        wheels = sorted(out.glob("frankenweb-*.whl"))
    if len(wheels) != 1:
        raise StoreError(f"expected one core wheel, found {[w.name for w in wheels]}")
    digest = sha256_file(wheels[0])
    dest = paths.store / "cas" / "sha256" / digest[:2] / digest / wheels[0].name
    if not dest.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + f".tmp-{os.getpid()}")
        shutil.copyfile(wheels[0], tmp)
        os.replace(tmp, dest)
    return dest


# --- pointers --------------------------------------------------------------------


def read_pointer(paths: Paths, name: str) -> str | None:
    p = paths.store / name
    if not p.is_file():
        return None
    return p.read_text().strip() or None


def set_current(paths: Paths, genid: str) -> None:
    if not (paths.gen_dir / genid / "resolved.json").is_file():
        raise StoreError(f"generation {genid} is not in the store")
    cur = read_pointer(paths, "current")
    if cur == genid:
        return
    if cur:
        atomic_write(paths.store / "previous", cur + "\n")
    atomic_write(paths.store / "current", genid + "\n")


def use(paths: Paths, target: str, *, check_files: bool = True) -> str:
    """Flip the live generation to a genid, a unique genid prefix, or 'previous'.

    The target is verified first: a generation whose trees changed is refused.
    `check_files=False` is for a flip with no launcher running: only resolved.json is
    read, because the launcher verifies the live generation before it starts the core."""
    with locked(paths):
        if target == "previous":
            prev = read_pointer(paths, "previous")
            if not prev:
                raise StoreError("there is no previous generation")
            target = prev
        if not target or target.startswith("."):
            raise StoreError(f"{target!r} is not a generation id")
        matches = [g.name for g in generations(paths) if g.name.startswith(target)]
        if len(matches) != 1:
            raise StoreError(f"{target!r} matches {len(matches)} generations")
        if check_files:
            problems = verify(paths, matches[0])
            if problems:
                raise StoreError(f"generation {matches[0]} failed verify: {'; '.join(problems)}")
        else:
            try:
                resolved(paths, matches[0])
            except (OSError, ValueError) as exc:
                raise StoreError(
                    f"generation {matches[0]}: resolved.json unreadable: {type(exc).__name__}"
                ) from exc
        set_current(paths, matches[0])
        return matches[0]


def generations(paths: Paths) -> list[Path]:
    if not paths.gen_dir.is_dir():
        return []
    gens = [
        g
        for g in paths.gen_dir.iterdir()
        if not g.name.startswith(".") and (g / "resolved.json").is_file()
    ]
    return sorted(gens, key=lambda g: g.stat().st_mtime)


def resolved(paths: Paths, genid: str | None = None) -> dict[str, Any]:
    genid = genid or read_pointer(paths, "current")
    if not genid:
        raise StoreError("no live generation; run fw engines sync --locked")
    return json.loads((paths.gen_dir / genid / "resolved.json").read_text())


# --- sync ------------------------------------------------------------------------


@dataclass
class SyncResult:
    genid: str
    created: bool
    activated: bool
    live_problems: list[str] = field(default_factory=list)


def _group_project(paths: Paths, lk: lock_mod.Lock, group: str) -> Path:
    info = lk.data["groups"][group]
    if group == "core":
        project = paths.local / "groups" / "core" if info["source"] == "local" else paths.defaults
    else:
        project = lock_mod.group_dir(paths, group, info["source"] == "local")
    uv_lock = project / "uv.lock"
    if not uv_lock.is_file():
        raise StoreError(f"{group}: {uv_lock} is missing")
    if sha256_file(uv_lock) != info["uv_lock_sha256"]:
        raise StoreError(f"{group}: uv.lock does not match the lock's hash; relock")
    return project


def sync(paths: Paths, activate: str = "if-none", *, stage_live: str | None = None) -> SyncResult:
    """fw engines sync --locked: fill the store for the chosen lock, refuse any mismatch.

    activate: "yes" flips current to the new generation, "no" never, "if-none" only
    when there is no live one yet, or when the live one was built by an fw from
    before the pinned interpreter record (a one-time upgrade: the launcher refuses to
    start from it). Any other live generation stays live, even one that fails verify:
    it may be a deliberate rollback, so the problems are reported and the flip is his
    (`fw engines sync --locked --activate`).
    """
    with locked(paths):
        protected = None
        if stage_live is not None:
            if (
                activate != "no"
                or read_pointer(paths, "current") != stage_live
                or verify(paths, stage_live)
            ):
                raise StoreError("staging requires an unchanged, verified live generation")
            protected = resolved(paths, stage_live)
        return _sync(paths, activate, protected)


def _sync(paths: Paths, activate: str, protected: dict | None = None) -> SyncResult:
    check_dirs(paths)
    clean_stale_tmp(paths)
    cfg, lk = lock_mod.choose(paths)
    wheel = core_wheel(paths)
    binary = ""
    if any(s.kind == "cargo" for s in cfg.enabled()):
        try:
            binary = cargo.build_hash(paths, lk.data["engines"].get(cargo.NAME, {}))
        except (ValueError, OSError) as exc:
            raise StoreError(f"invalid local document build: {exc}") from exc
    genid = sha256_bytes((lk.identity + sha256_file(wheel) + binary).encode())[:16]
    gdir = paths.gen_dir / genid
    _check_native_locks(paths, cfg, lk)  # also for a generation already in the store
    created = False
    if (gdir / "resolved.json").is_file() and not verify(paths, genid):
        pass  # in the store and every tree still matches
    else:
        # New, or in the store but changed: the build rehashes every tree and
        # rebuilds what changed.
        created = True
        if protected and protected["genid"] == genid:
            raise StoreError("cannot rebuild the live generation in staging")
        doc = _build(paths, cfg, lk, wheel, genid, protected)
        tmp = paths.gen_dir / f".{genid}.tmp-{os.getpid()}"
        if tmp.exists():
            shutil.rmtree(tmp)
        try:
            tmp.mkdir(parents=True)
            if binary:
                try:
                    doc["engines"][cargo.NAME].update(cargo.install(paths, tmp, gdir, binary))
                except (OSError, ValueError) as exc:
                    raise StoreError(f"cannot install local document build: {exc}") from exc
            shutil.copyfile(lk.path, tmp / lk.path.name)
            (tmp / "resolved.json").write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
            # A changed generation is moved aside and replaced by two renames, so a core
            # start never finds the directory gone for longer than that.
            old = paths.gen_dir / f".{genid}.old-{os.getpid()}"
            if gdir.exists():
                os.rename(gdir, old)
            os.rename(tmp, gdir)
            shutil.rmtree(old, ignore_errors=True)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
    activated = False
    live = read_pointer(paths, "current")
    live_problems = verify(paths, live) if live and live != genid else []
    if activate == "yes" or (activate == "if-none" and (not live or _pre_fix(paths, live))):
        set_current(paths, genid)
        activated = True
        live_problems = []
    return SyncResult(genid, created, activated, live_problems)


def fix_hint(genid: str) -> str:
    """What to do about a live generation that fails verify (launcher log, fw engines status)."""
    return (
        "Fix: fw engines use <a generation that verifies> (check one with fw engines verify"
        " --generation <id>; fw engines use also restarts the core). If it belongs to the"
        " lock in use,"
        f" fw engines sync --locked rebuilds it; then fw engines use {genid}."
    )


def _pre_fix(paths: Paths, genid: str) -> bool:
    """Built by an fw from before the pinned interpreter record (readable, no "python")."""
    try:
        return "python" not in resolved(paths, genid)
    except OSError, ValueError:
        return False


def _check_native_locks(paths: Paths, cfg: Config, lk: lock_mod.Lock) -> None:
    """Every native lock the generation needs must match the aggregate lock's hash."""
    enabled = cfg.enabled()
    for group in sorted({s.group for s in enabled if s.kind == "pypi"} | {"core"}):
        if group not in lk.data.get("groups", {}):
            raise StoreError(f"group {group} is not in {lk.path.name}")
        _group_project(paths, lk, group)
    _check_browser_locks(paths, lk, [s for s in enabled if s.kind in BROWSER_PACKAGES])
    if any(s.kind == "github-release" for s in enabled):
        mdir = _mise_dir(paths, lk)
        if sha256_file(mdir / "mise.lock") != lk.data["groups"]["mise"]["mise_lock_sha256"]:
            raise StoreError("mise.lock does not match the lock's hash; relock")


def _check_browser_locks(paths: Paths, lk: lock_mod.Lock, specs: list) -> None:
    """Every enabled browser is locked, for the follows version the core uv.lock pins
    and for the install arguments the config names."""
    if not specs:
        return
    versions = pypi.locked_versions(_group_project(paths, lk, "core") / "uv.lock")
    locked = lk.data.get("browsers", {})
    for s in specs:
        e = locked.get(s.id)
        if not e or not e.get("revisions"):
            raise StoreError(f"{s.id} is enabled but not in {lk.path.name}; relock")
        pkg = BROWSER_PACKAGES[s.kind]
        if e.get("follows") != f"{pkg}=={versions.get(pkg)}":
            raise StoreError(
                f"{s.id}: the lock follows {e.get('follows')}, uv.lock has"
                f" {pkg}=={versions.get(pkg)}; relock"
            )
        if e.get("install") != list(s.table["install"]) or e.get("kind") != s.kind:
            raise StoreError(f"{s.id}: the lock was made for other install arguments; relock")


def _mise_dir(paths: Paths, lk: lock_mod.Lock) -> Path:
    return lock_mod.mise_dir(
        paths, lk.is_local and lk.data.get("groups", {}).get("mise", {}).get("source") == "local"
    )


def _build(
    paths: Paths,
    cfg: Config,
    lk: lock_mod.Lock,
    wheel: Path,
    genid: str,
    protected: dict | None = None,
) -> dict:
    enabled = cfg.enabled()
    if protected:
        # python_dir may purge caches or reinstall Python. Staging can only use
        # the verified interpreter as is, including when building new venvs.
        record = protected["python"]
        py = Path(record["path"])
        if (
            record["version"] != pypi.PYTHON
            or pypi.python_marker(py).read_text().strip() != record["tree_sha256"]
            or any(py.rglob("__pycache__"))
        ):
            raise StoreError("the shared interpreter needs maintenance")
    else:
        py = pypi.python_dir(paths.store)
    doc: dict[str, Any] = {
        "python": {"version": pypi.PYTHON, "path": str(py), "tree_sha256": pypi.python_tree(py)},
        "genid": genid,
        "lock": lk.path.name,
        "lock_identity": lk.identity,
        "config_sha256": cfg.sha256,
        "core_wheel": {"name": wheel.name, "sha256": sha256_file(wheel)},
        "groups": {},
        "engines": {},
    }
    groups = {s.group for s in enabled if s.kind == "pypi"} | {"core"}
    for group in sorted(groups):
        if group not in lk.data.get("groups", {}):
            raise StoreError(f"group {group} is not in {lk.path.name}")
        project = _group_project(paths, lk, group)
        venv, tree = pypi.sync_group(
            paths.store,
            group,
            project,
            wheel if group == "core" else None,
            verified_python=py if protected else None,
        )
        doc["groups"][group] = {"venv": str(venv), "tree_sha256": tree}
    browser_specs = [s for s in enabled if s.kind in BROWSER_PACKAGES]
    if browser_specs:
        entries = {s.id: lk.data["browsers"][s.id] for s in browser_specs}
        core_python = Path(doc["groups"]["core"]["venv"]) / "bin" / "python"
        if protected:
            key = browsers.registry_key(entries)
            registry = paths.store / "browsers" / key
            if registry.exists() and browsers.verify_registry(registry, browsers.wanted(entries)):
                raise StoreError("the browser registry needs maintenance")
        registry, key = browsers.sync(
            paths.store, browser_specs, entries, core_python, pypi.store_tmp(paths.store)
        )
        doc["browsers"] = {
            "path": str(registry),
            "key": key,
            "revisions": browsers.wanted(entries),
            "entries": {
                eid: {"kind": e["kind"], "follows": e["follows"], "install": e["install"]}
                for eid, e in entries.items()
            },
        }
    mise_dir = _mise_dir(paths, lk)
    shared_installs = {
        e["path"]: e for e in (protected or {}).get("engines", {}).values() if "path" in e
    }
    for s in [s for s in enabled if s.kind not in BROWSER_PACKAGES]:
        locked = lk.data["engines"].get(s.id)
        if locked is None:
            raise StoreError(f"{s.id} is enabled but not in {lk.path.name}")
        entry: dict[str, Any] = {
            "kind": s.kind,
            "resolved": locked["resolved"],
            "update": s.update,
            "run_mode": s.run_mode,
            "entry": s.table.get("entry", ""),
            "cost": s.get("cost", ""),
        }
        if s.kind == "pypi":
            entry["group"] = s.group
        elif s.kind == "github-release":
            shared = shared_installs.get(str(github_release.install_path(s, paths.store)))
            if shared:
                if shared.get("asset_sha256") != locked["asset_sha256"]:
                    raise StoreError("the release would overwrite a live install")
                install, tree = Path(shared["path"]), shared["tree_sha256"]
            else:
                install, tree = github_release.sync(s, mise_dir, paths.store)
            entry.update(path=str(install), tree_sha256=tree, asset_sha256=locked["asset_sha256"])
        elif s.kind == "remote":
            entry["base_url"] = locked["resolved"]
        doc["engines"][s.id] = entry
    return doc


# --- verify, gc ------------------------------------------------------------------


def verify(paths: Paths, genid: str | None = None, *, engines: set[str] | None = None) -> list[str]:
    """Rehash the generation or the selected engines' artifacts (offline)."""
    try:
        doc = resolved(paths, genid)
    except (OSError, ValueError) as exc:
        return [f"resolved.json unreadable: {type(exc).__name__}"]
    problems = []
    browser_ids = set(doc.get("browsers", {}).get("entries", {}))
    installed = doc["engines"]
    if engines is not None:
        for missing in sorted(engines - installed.keys() - browser_ids):
            problems.append(f"{missing}: not in this generation")
        installed = {eid: e for eid, e in installed.items() if eid in engines}
        for eid, e in installed.items():
            if e.get("kind") == "cargo" and "tree_sha256" not in e:
                problems.append(f"{eid}: missing local build")
    groups = {e.get("group") for e in installed.values()}
    try:
        check_dirs(paths)  # a tree reached through a link is not the store's
    except StoreError as exc:
        problems.append(str(exc))
    py = doc.get("python")
    if py is None:
        problems.append("no pinned interpreter recorded (built by an older fw); sync again")
    else:
        pdir = Path(py["path"])
        if not pdir.is_dir():
            problems.append(f"interpreter {pdir} is missing")
        elif pypi.python_tree(pdir) != py["tree_sha256"]:
            problems.append("interpreter changed since sync")
    for group, info in doc["groups"].items():
        if engines is not None and group not in groups:
            continue
        venv = Path(info["venv"])
        if not venv.is_dir():
            problems.append(f"group {group}: {venv} is missing")
        elif tree_sha256(venv) != info["tree_sha256"]:
            problems.append(f"group {group}: venv changed since sync")
        elif py is not None and not pypi.link_ok(venv, Path(py["path"])):
            problems.append(f"group {group}: venv does not use the pinned interpreter")
    for eid, e in installed.items():
        if "tree_sha256" in e:
            p = Path(e["path"])
            if e.get("kind") == "cargo" and not plain_dir(p):
                problems.append(f"{eid}: missing or linked install")
            elif not p.is_dir():
                problems.append(f"{eid}: {p} is missing")
            elif tree_sha256(p) != e["tree_sha256"]:
                problems.append(f"{eid}: install changed since sync")
    if "browsers" in doc and (engines is None or browser_ids & engines):
        b = doc["browsers"]
        problems += browsers.verify_registry(Path(b["path"]), b["revisions"])
    wheel = doc["core_wheel"]
    cas = paths.store / "cas" / "sha256" / wheel["sha256"][:2] / wheel["sha256"] / wheel["name"]
    if not cas.is_file() or sha256_file(cas) != wheel["sha256"]:
        problems.append("core wheel missing or changed in the store")
    return problems


def _remove(p: Path) -> None:
    """Delete a store entry; a link goes, its target stays."""
    if plain_dir(p):
        shutil.rmtree(p)  # rmtree never follows links inside the tree
    else:
        p.unlink(missing_ok=True)


def gc(paths: Paths, keep: int = 5) -> list[str]:
    """Drop generations beyond the newest `keep` (live and previous always stay)."""
    if keep < 0:
        raise StoreError("keep must be 0 or more")
    with locked(paths):
        return _gc(paths, keep)


def _gc(paths: Paths, keep: int) -> list[str]:
    check_dirs(paths)
    dropped = clean_stale_tmp(paths)
    groups = (
        [g for g in paths.engines_dir.glob("group-*") if plain_dir(g)]
        if plain_dir(paths.engines_dir)
        else []
    )
    for gdir in groups:
        for bad in gdir.glob(".bad-*"):
            _remove(bad)
            dropped.append(str(bad.relative_to(paths.store)))
    gens = generations(paths)
    pinned = {read_pointer(paths, "current"), read_pointer(paths, "previous")}
    newest = gens[len(gens) - keep :] if keep > 0 else []
    keep_set = {g.name for g in newest} | {p for p in pinned if p}
    for g in gens:
        if g.name not in keep_set:
            shutil.rmtree(g)
            dropped.append(g.name)
    # Kept entries are matched by name, never by path: the store may be reached
    # through another spelling (a link, a relative path) than the one in resolved.json.
    referenced: set[tuple[str, str]] = set()
    registries: set[str] = set()
    for g in generations(paths):
        doc = json.loads((g / "resolved.json").read_text())
        referenced |= {
            (Path(i["venv"]).parent.name, Path(i["venv"]).name) for i in doc["groups"].values()
        }
        if doc.get("browsers"):
            registries.add(doc["browsers"]["key"])
    broot = paths.store / "browsers"
    if plain_dir(broot):
        for reg in broot.iterdir():
            if reg.name.startswith(".bad-") or (
                not reg.name.startswith(".") and reg.name not in registries
            ):
                _remove(reg)
                dropped.append(str(reg.relative_to(paths.store)))
    old_ops = paths.store / "op"  # a check_dirs name, so never a link
    for old in old_ops.iterdir() if old_ops.is_dir() else ():
        if old.name != optool.VERSION:
            _remove(old)
            dropped.append(str(old.relative_to(paths.store)))
    for gdir in groups:
        for venv in gdir.iterdir():
            if venv.name.startswith(".") or not (plain_dir(venv) or venv.is_symlink()):
                continue
            if (gdir.name, venv.name) not in referenced:
                _remove(venv)
                dropped.append(str(venv.relative_to(paths.store)))
    return dropped
