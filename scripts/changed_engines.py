"""Print enabled engines whose checked-in inputs differ from a PR base."""

import sys

from check_engine_licences import before, git, python_group, read

from frankenweb.config import Config


def affected(base: str) -> list[str]:
    files = set(git("diff", "--name-only", "--no-renames", base, "HEAD").splitlines())
    groups = {python_group(path) for path in files}
    if "pyproject.toml" in files:
        groups.add("core")
    config = Config(read("engines.toml"), False)
    previous = Config(before(base, "engines.toml"), False)
    old_specs = {(spec.section, spec.id): spec.table for spec in previous.specs()}
    lock, old_lock = read("engines.lock"), before(base, "engines.lock")
    selected = []
    for spec in config.enabled():
        module = spec.table.get("entry", "").partition(":")[0]
        adapter = module.replace(".", "/")
        recipe = spec.table.get("path", f"engines/{spec.id}") + "/"
        if spec.section == "browsers":
            adapter = f"frankenweb/engines/{spec.kind}"
        browser = spec.section == "browsers" or spec.table.get("package") in {
            "playwright",
            "patchright",
        }
        if (
            spec.table != old_specs.get((spec.section, spec.id))
            or lock.get(spec.section, {}).get(spec.id)
            != old_lock.get(spec.section, {}).get(spec.id)
            or f"src/{adapter}.py" in files
            or any(p.startswith(f"src/{adapter}/") for p in files if adapter)
            or any(p.startswith(recipe) and not p.endswith(".md") for p in files)
            or (browser and "src/frankenweb/engines/_browser.py" in files)
            or (spec.kind == "pypi" and spec.group in groups)
            or (spec.section == "browsers" and "core" in groups)
            or (spec.kind == "github-release" and "engines/mise/mise.lock" in files)
        ):
            selected.append(spec.id)
    return selected


if __name__ == "__main__":
    for engine in affected(sys.argv[1]):
        print(engine)
