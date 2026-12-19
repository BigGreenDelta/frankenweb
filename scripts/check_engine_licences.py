"""Report changed engine pins and Python lock entries against the licence policy."""

import subprocess
import sys
import tomllib
from pathlib import Path

from frankenweb.config import Config, inproc_ok, licence_problem


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True)


def before(base: str, path: str) -> dict:
    if not git("ls-tree", "--name-only", base, "--", path):
        return {}
    return tomllib.loads(git("show", f"{base}:{path}"))


def read(path: str) -> dict:
    file = Path(path)
    return tomllib.loads(file.read_text()) if file.is_file() else {}


def changed_rows(previous: list[dict], current: list[dict]) -> list[dict]:
    return [row for row in current if row not in previous]


def python_group(path: str) -> str | None:
    parts = Path(path).parts
    if parts == ("uv.lock",):
        return "core"
    if len(parts) == 4 and parts[:2] == ("engines", "groups") and parts[3] == "uv.lock":
        return parts[2]
    return None


def main(base: str) -> int:
    files = set(git("diff", "--name-only", "--no-renames", base, "HEAD").splitlines())
    locks = {path: group for path in sorted(files) if (group := python_group(path))}
    pin_files = {"engines.toml", "engines.lock", "engines/mise/mise.lock"}
    if not locks and not files & pin_files:
        return 0

    cfg = Config(read("engines.toml"), False)
    old_cfg = Config(before(base, "engines.toml"), False)
    old_specs = {(s.section, s.id): s.table for s in old_cfg.specs()}
    old_lock = before(base, "engines.lock")
    lock = read("engines.lock")
    old_mise = before(base, "engines/mise/mise.lock").get("tools", {})
    mise = read("engines/mise/mise.lock").get("tools", {})
    declared = read("docs/provenance/dependency-licences.toml")
    packages = {}
    problems = []
    for spec in cfg.specs():
        licence = spec.get("licence", "")
        if spec.kind == "pypi":
            package = spec.table["package"].partition("[")[0].lower().replace("_", "-")
            packages[spec.group, package, spec.table["version"].removeprefix("==")] = spec

        pin = lock.get(spec.section, {}).get(spec.id)
        old_pin = old_lock.get(spec.section, {}).get(spec.id)
        old_table = old_specs.get((spec.section, spec.id), {})
        backend = f"github:{spec.table.get('repo')}"
        mise_changed = spec.kind == "github-release" and mise.get(backend) != old_mise.get(backend)
        pin_fields = {"package", "version", "tag", "repo", "asset", "digest", "licence", "follows"}
        if (
            pin != old_pin
            or mise_changed
            or any(spec.table.get(key) != old_table.get(key) for key in pin_fields)
        ):
            print(f"{spec.id}: {licence or 'undeclared'}")
            if problem := licence_problem(spec):
                problems.append(problem)

    for path, group in locks.items():
        previous = before(base, path).get("package", [])
        for row in changed_rows(previous, read(path).get("package", [])):
            if set(row.get("source", {})) & {"editable", "virtual"}:
                continue
            name, version = row["name"], row["version"]
            dependency = f"{name}=={version}"
            spec = packages.get((group, name, version))
            licence = spec.get("licence", "") if spec else declared.get(dependency, "")
            print(f"{path}: {dependency}: {licence or 'undeclared'}")
            if not inproc_ok(licence):
                problems.append(f"{dependency}: missing or disallowed Python dependency licence")
    for problem in problems:
        print(problem, file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
