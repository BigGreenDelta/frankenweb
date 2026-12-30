"""Browser builds for Playwright and Patchright, in the store.

The version of the `follows` package (playwright, patchright) in the core group's
uv.lock fixes the browser revisions. `fw engines lock` installs them once into a
throwaway directory under <store>/tmp, with the package installed from the core
group's uv.lock pins and hashes (fresh downloads, no uv cache), and records each
revision folder with its tree hash. The installers do not check what they
download, so that hash is the integrity check: the first download is the anchor,
and the caller's PLAYWRIGHT_* settings (another download host) never apply.
`fw engines sync` installs them again with the generation's own core venv into
<store>/browsers/<key>/ (key: the hash of the lock's browser entries), checks every
folder against the lock before the directory is renamed into place, and records it
in resolved.json. Verify rehashes the folders; gc drops directories no kept
generation names.

One directory holds every browser of a generation: Playwright and Patchright both
read the one PLAYWRIGHT_BROWSERS_PATH, and their revisions differ. A folder both
need (ffmpeg) is installed once and must hash the same for both.

Playwright's own browser GC is off (PLAYWRIGHT_SKIP_BROWSER_GC=1): it deletes
revisions no installed client needs, which would remove a rollback generation's
browser. Host validation is off at install and at launch: at launch it writes a
DEPENDENCIES_VALIDATED marker into the browser folder, which would change its
hash (and the store is not the browser's to write). Missing system libraries
show in the health check instead.

At run time `prepare_environ` points both drivers at the generation's directory.
As root (the container) it routes the driver through browser-node, which drops
it and every browser to fw with no capabilities; where op is not on a uid of its
own (secrets.browser_gate) it points the driver at a path that does not exist,
so no in-process engine can start a browser.
"""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from ..config import BROWSER_PACKAGES, EngineSpec
from ..util import ToolError, run, sha256_bytes, tree_hashes

# Every revision is the build for this platform; the chromium archives are the
# same for any glibc Linux. Pinned so a lock made on one distro matches a sync
# on another.
HOST_PLATFORM = "ubuntu24.04-x64"
NODE_WRAPPER = Path("/usr/local/libexec/frankenweb/browser-node")
REFUSED_NODE = "/nonexistent/frankenweb-browsers-refused"
INSTALL_LEFTOVERS = (".links", "__dirlock")  # the installer's own GC records and lock
BROWSER_MODULES = {"playwright": "playwright", "patchright": "patchright"}


class BrowserError(RuntimeError):
    pass


def install_env(registry: Path, tmpdir: Path | None = None) -> dict[str, str]:
    env = {
        "PLAYWRIGHT_BROWSERS_PATH": str(registry),
        "PLAYWRIGHT_SKIP_BROWSER_GC": "1",
        "PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS": "1",
        "PLAYWRIGHT_HOST_PLATFORM_OVERRIDE": HOST_PLATFORM,
        "PLAYWRIGHT_DOWNLOAD_NO_PROGRESS": "1",
    }
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
    return env


def folder_hashes(registry: Path) -> dict[str, str]:
    """Tree hash of every revision folder; links and stray files are refused."""
    folders = []
    for entry in sorted(registry.iterdir()):
        if entry.name in INSTALL_LEFTOVERS:
            continue
        if entry.is_symlink() or not entry.is_dir():
            raise BrowserError(f"{entry.name} in {registry} is not a plain directory")
        folders.append(entry)
    return dict(zip([f.name for f in folders], tree_hashes(folders), strict=True))


def _clean_leftovers(registry: Path) -> None:
    for name in INSTALL_LEFTOVERS:
        p = registry / name
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)


def installer_environ(registry: Path, tmpdir: Path | None) -> dict[str, str]:
    """The installer's whole environment: ours, without the caller's PLAYWRIGHT_*
    and npm_config_* settings (another download host, another browsers path)."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PLAYWRIGHT_", "npm_config_", "NPM_CONFIG_"))
    }
    env.update(install_env(registry, tmpdir))
    return env


def install(python: list[str], spec: EngineSpec, registry: Path, tmpdir: Path | None) -> None:
    """Run `<python> -m <playwright|patchright> install <args>` into registry."""
    module = BROWSER_MODULES[spec.kind]
    done = subprocess.run(
        [*python, "-m", module, "install", *spec.table["install"]],
        env=installer_environ(registry, tmpdir),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    if done.returncode:
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-15:])
        raise ToolError(f"{module} install {spec.id} failed (exit {done.returncode}):\n{tail}")


def closure(uv_lock: Path, root: str) -> set[str]:
    """The package and everything it depends on, by the core group's uv.lock."""
    from .pypi import norm

    with uv_lock.open("rb") as f:
        packages = {norm(p["name"]): p for p in tomllib.load(f).get("package", [])}
    seen: set[str] = set()
    todo = [norm(root)]
    while todo:
        name = todo.pop()
        if name in seen or name not in packages:
            continue
        seen.add(name)
        todo += [norm(d["name"]) for d in packages[name].get("dependencies", [])]
    return seen


def pick_requirements(exported: str, names: set[str]) -> str:
    """The blocks of a `uv export` requirements file (with hashes) for these names."""
    from .pypi import norm

    blocks: list[list[str]] = []
    for line in exported.splitlines():
        if line and not line[0].isspace() and not line.startswith("#"):
            blocks.append([line])
        elif blocks and line.strip():
            blocks[-1].append(line)
    out = []
    for block in blocks:
        name = norm(re.split(r"[=<>!~;\s\[]", block[0], maxsplit=1)[0])
        if name in names:
            out.append("\n".join(block))
    return "\n".join(out) + "\n" if out else ""


def lock_python(core_project: Path, pkg: str, workdir: Path) -> list[str]:
    """An interpreter with `pkg` installed the way a generation's core venv has it:
    the core group's uv.lock pins and hashes (--require-hashes), fresh downloads
    (--no-cache), temporary files in the store's tmp. It runs the lock-time install."""
    from . import pypi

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
            str(core_project),
        ],
        env={"UV_NO_PROGRESS": "1", "TMPDIR": str(workdir)},
        what="uv export core",
    )
    picked = pick_requirements(reqs, closure(core_project / "uv.lock", pkg))
    if not re.search(rf"^{re.escape(pypi.norm(pkg))}==", picked, re.M):
        raise BrowserError(f"{pkg} is not in the core group's requirements")
    if "--hash=" not in picked:
        raise BrowserError(f"the core group's export for {pkg} carries no hashes")
    venv = workdir / f"lock-venv-{pkg}"
    if venv.exists():
        shutil.rmtree(venv)
    env = {"UV_NO_PROGRESS": "1", "TMPDIR": str(workdir), "UV_LINK_MODE": "copy"}
    run(
        ["uv", "venv", "--no-cache", "--no-project", "--python", pypi.PYTHON, str(venv)],
        env=env,
        what="uv venv (browser lock)",
    )
    (venv / "fw-requirements.txt").write_text(picked)
    run(
        [
            "uv",
            "pip",
            "sync",
            "--no-cache",
            "--require-hashes",
            "--python",
            str(venv / "bin" / "python"),
            str(venv / "fw-requirements.txt"),
        ],
        env=env,
        what=f"uv pip sync {pkg} (browser lock)",
    )
    return [str(venv / "bin" / "python"), "-I", "-B"]


def lock_entries(
    specs: list[EngineSpec],
    core_project: Path,
    old: dict[str, Any],
    workdir: Path,
) -> dict[str, dict[str, Any]]:
    """The lock's [browsers.*] entries.

    An entry whose follows pin and install arguments did not change is kept as it
    is (no download). Otherwise the browsers are installed into a throwaway directory
    under <store>/tmp, by the package as the core group's uv.lock pins and hashes it
    (lock_python), and hashed."""
    from .pypi import locked_versions

    versions = locked_versions(core_project / "uv.lock")
    out: dict[str, dict[str, Any]] = {}
    todo: list[EngineSpec] = []
    for s in specs:
        pkg = BROWSER_PACKAGES[s.kind]
        got = versions.get(pkg)
        if not got:
            raise BrowserError(f"{s.id}: {pkg} is not in the core group's uv.lock")
        follows = f"{pkg}=={got}"
        prev = old.get(s.id) or {}
        if (
            prev.get("follows") == follows
            and prev.get("install") == list(s.table["install"])
            and prev.get("revisions")
        ):
            out[s.id] = {**prev, "update": s.update}
        else:
            todo.append(s)
            out[s.id] = {
                "kind": s.kind,
                "follows": follows,
                "install": list(s.table["install"]),
                "update": s.update,
            }
    for s in todo:
        reg = workdir / f"lock-{s.id}"
        if reg.exists():
            shutil.rmtree(reg)
        reg.mkdir(parents=True)
        try:
            pkg = BROWSER_PACKAGES[s.kind]
            install(lock_python(core_project, pkg, workdir), s, reg, workdir)
            _clean_leftovers(reg)
            out[s.id]["revisions"] = folder_hashes(reg)
            if not out[s.id]["revisions"]:
                raise BrowserError(f"{s.id}: {pkg} installed nothing")
        finally:
            shutil.rmtree(reg, ignore_errors=True)
            shutil.rmtree(workdir / f"lock-venv-{BROWSER_PACKAGES[s.kind]}", ignore_errors=True)
    check_shared(out)
    return out


def check_shared(entries: dict[str, dict[str, Any]]) -> None:
    """A folder two entries install (ffmpeg) must hash the same for both."""
    seen: dict[str, tuple[str, str]] = {}
    for eid, e in sorted(entries.items()):
        for folder, digest in e.get("revisions", {}).items():
            if folder in seen and seen[folder][1] != digest:
                raise BrowserError(
                    f"{eid} and {seen[folder][0]} both install {folder} with different contents"
                )
            seen.setdefault(folder, (eid, digest))


def registry_key(entries: dict[str, dict[str, Any]]) -> str:
    body = {
        eid: {k: e[k] for k in ("kind", "follows", "install", "revisions")}
        for eid, e in entries.items()
    }
    return sha256_bytes(json.dumps(body, sort_keys=True).encode())[:16]


def wanted(entries: dict[str, dict[str, Any]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for e in entries.values():
        out.update(e["revisions"])
    return out


def verify_registry(registry: Path, want: dict[str, str]) -> list[str]:
    """Rehash a registry against the recorded folders (offline)."""
    if registry.is_symlink() or not registry.is_dir():
        return [f"browsers: {registry} is missing"]
    try:
        got = folder_hashes(registry)
    except BrowserError as exc:
        return [f"browsers: {exc}"]
    problems = []
    for folder, digest in sorted(want.items()):
        if folder not in got:
            problems.append(f"browsers: {folder} is missing")
        elif got[folder] != digest:
            problems.append(f"browsers: {folder} changed since sync")
    extra = sorted(set(got) - set(want))
    if extra:
        problems.append(f"browsers: unexpected {', '.join(extra)} in {registry.name}")
    leftovers = [n for n in INSTALL_LEFTOVERS if (registry / n).exists()]
    if leftovers:
        problems.append(f"browsers: unexpected {', '.join(leftovers)} in {registry.name}")
    return problems


def sync(
    store: Path,
    specs: list[EngineSpec],
    entries: dict[str, dict[str, Any]],
    core_python: Path,
    tmpdir: Path,
) -> tuple[Path, str]:
    """Install the lock's browsers into <store>/browsers/<key>/ (or reuse it).

    A directory that no longer matches the lock is moved aside as .bad-<key>-...
    and installed again. The new install is checked against the lock before it is
    renamed into place: a download that differs from what was locked is refused."""
    from .pypi import quarantine  # one quarantine naming for the whole store

    key = registry_key(entries)
    root = store / "browsers"
    dest = root / key
    want = wanted(entries)
    if dest.exists() or dest.is_symlink():
        if not verify_registry(dest, want):
            return dest, key
        if dest.is_symlink():
            dest.unlink()
        else:
            quarantine(dest)
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        # store.check_dirs refuses this first; a link here would put the registry,
        # and later gc, in its target.
        raise BrowserError(f"{root} is not a plain directory")
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f".{key}.tmp-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        tmp.mkdir()
        for s in specs:
            # -B: no bytecode written into the core venv (its tree hash would change).
            install([str(core_python), "-I", "-B"], s, tmp, tmpdir)
        _clean_leftovers(tmp)
        problems = verify_registry(tmp, want)
        if problems:
            raise BrowserError(
                "the browsers downloaded do not match the lock: " + "; ".join(problems)
            )
        os.rename(tmp, dest)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    return dest, key


# --- run time --------------------------------------------------------------------


def runtime_env(registry: Path, gate_problem: str | None, is_root: bool) -> dict[str, str]:
    """The variables the drivers read when an engine starts them."""
    env = install_env(registry)
    env.pop("PLAYWRIGHT_HOST_PLATFORM_OVERRIDE")
    env["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] = "1"  # never fetch at run time
    if gate_problem is not None:
        env["PLAYWRIGHT_NODEJS_PATH"] = REFUSED_NODE
    elif is_root:
        env["PLAYWRIGHT_NODEJS_PATH"] = str(NODE_WRAPPER)
    return env


def prepare_environ(
    resolved_doc: dict[str, Any], environ: dict[str, str] | Any = None
) -> str | None:
    """Point Playwright and Patchright at this generation's browsers, before any
    engine starts a driver. Returns why browsers stay off, or None.

    As root, the driver must go through browser-node (drop to fw); without it, or
    where op shares our uid, the driver path is one that does not exist."""
    from ..secrets import browser_gate

    environ = os.environ if environ is None else environ
    doc = resolved_doc.get("browsers")
    is_root = os.geteuid() == 0
    problem = browser_gate(dict(environ))
    if problem is None and is_root and not os.access(NODE_WRAPPER, os.X_OK):
        problem = f"browsers stay off: {NODE_WRAPPER} is missing, so they would run as root"
    if doc is None:
        environ["PLAYWRIGHT_NODEJS_PATH"] = REFUSED_NODE
        environ["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] = "1"
        return problem or "no browsers in this generation"
    environ.update(runtime_env(Path(doc["path"]), problem, is_root))
    return problem


HEALTH_SCRIPT = """
import json, sys
mod, genid = sys.argv[1], sys.argv[2]
from frankenweb.kinds import browsers
from frankenweb import store
from frankenweb.paths import resolve
problem = browsers.prepare_environ(store.resolved(resolve(), genid))
if problem:
    print(json.dumps({"ok": False, "detail": problem}))
    sys.exit(0)
api = __import__(mod + ".sync_api", fromlist=["sync_playwright"])
with api.sync_playwright() as p:
    b = p.chromium.launch(headless=True, timeout=60000)
    page = b.new_page()
    page.set_content("<p id=x>frankenweb health</p>")
    text = page.inner_text("#x")
    agent = page.evaluate("navigator.userAgent")
    version = b.version
    b.close()
print(json.dumps({"ok": text == "frankenweb health", "version": version, "agent": agent}))
"""


def health(core_python: Path, spec_kind: str, genid: str, environ: dict[str, str]) -> dict:
    """Launch the browser of one entry headless, render a fixed page, close it.

    Runs in a child (the generation's core interpreter, writing no bytecode): the
    driver and the browser never live in the calling process."""
    module = BROWSER_MODULES[spec_kind]
    done = subprocess.run(
        [str(core_python), "-I", "-B", "-c", HEALTH_SCRIPT, module, genid],
        capture_output=True,
        text=True,
        timeout=180,
        env=environ,
        stdin=subprocess.DEVNULL,
    )
    if done.returncode:
        tail = "\n".join(done.stderr.strip().splitlines()[-8:])
        return {"ok": False, "detail": f"exit {done.returncode}: {tail}"}
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except ValueError, IndexError:
        raise ToolError(f"health check printed no result: {done.stdout[-300:]}") from None
