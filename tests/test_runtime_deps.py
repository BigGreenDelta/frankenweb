"""Every third-party module the shipped code imports must come from a runtime
dependency. The image builds the core venv without the dev group, so a module
that only the dev group installs passes every test here and fails live (httpx
for the 1Password Connect calls did exactly that)."""

import ast
import importlib.metadata
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent
SRC = ROOT / "src" / "frankenweb"

# Modules that live in another engine group's venv, never in the core one.
OTHER_GROUPS = {"crawler"}  # searxncrawl, in its own worker venv


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def runtime_closure() -> set[str]:
    """Distributions the core venv gets: frankenweb's dependencies (with their
    extras), followed through uv.lock, without the dev group."""
    with (ROOT / "uv.lock").open("rb") as f:
        packages = {_norm(p["name"]): p for p in tomllib.load(f)["package"]}
    done: set[tuple[str, str]] = set()
    todo = [("frankenweb", "")]  # (package, extra or "" for its plain dependencies)
    while todo:
        name, extra = todo.pop()
        if (name, extra) in done:
            continue
        done.add((name, extra))
        package = packages[name]
        deps = (
            package.get("optional-dependencies", {}).get(extra, [])
            if extra
            else package.get("dependencies", [])
        )
        for dep in deps:
            dep_name = _norm(dep["name"])
            todo += [(dep_name, "")] + [(dep_name, e) for e in dep.get("extra", [])]
    return {name for name, _ in done}


def imported_modules() -> dict[str, str]:
    """Top-level third-party module -> first file that imports it."""
    out: dict[str, str] = {}
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in sys.stdlib_module_names or top == "frankenweb":
                    continue
                out.setdefault(top, str(path.relative_to(ROOT)))
    return out


def test_every_imported_module_is_a_runtime_dependency():
    runtime = runtime_closure()
    owners = importlib.metadata.packages_distributions()
    missing = {
        module: where
        for module, where in imported_modules().items()
        if module not in OTHER_GROUPS
        and not any(_norm(dist) in runtime for dist in owners.get(module, []))
    }
    assert not missing, f"imported but not a runtime dependency (dev only?): {missing}"


def test_the_connect_client_is_a_runtime_dependency():
    assert "httpx" in runtime_closure()
