"""Report changed engine pins and Python lock entries against the licence policy."""

import json
import subprocess
import sys
import tomllib
from functools import cache
from http.client import IncompleteRead
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

from packaging.licenses import InvalidLicenseExpression, canonicalize_license_expression

from frankenweb.config import Config, inproc_ok, licence_problem

PYPI = "https://pypi.org/simple"
LEGACY_LICENCES = {
    "Apache 2.0": "Apache-2.0",
    "Apache License 2.0": "Apache-2.0",
    "Apache Software License": "Apache-2.0",
    "BSD License": "BSD",
    "BSD": "BSD",
    "ISC License (ISCL)": "ISC",
    "MIT License": "MIT",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "Python Software Foundation License": "PSF-2.0",
    "The Unlicense (Unlicense)": "Unlicense",
    "GNU General Public License v2 (GPLv2)": "GPL-2.0-only",
    "GNU General Public License v2 or later (GPLv2+)": "GPL-2.0-or-later",
    "GNU General Public License v3 (GPLv3)": "GPL-3.0-only",
    "GNU General Public License v3 or later (GPLv3+)": "GPL-3.0-or-later",
    "GNU Lesser General Public License v2.1 (LGPLv2.1)": "LGPL-2.1-only",
    "GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0-only",
    "GNU Affero General Public License v3": "AGPL-3.0-only",
    "GNU Affero General Public License v3 or later (AGPLv3+)": "AGPL-3.0-or-later",
}


def spdx(value: str) -> str:
    try:
        return str(canonicalize_license_expression(value))
    except InvalidLicenseExpression:
        return ""


def metadata_licence(expression: str, legacy: str, classifiers: list[str]) -> str:
    if expression.strip():
        return spdx(expression)
    legacy = legacy.strip()
    if licence := LEGACY_LICENCES.get(legacy) or spdx(legacy):
        return licence

    # Multiple classifiers do not say whether the licences are alternatives.
    prefix = "License :: OSI Approved :: "
    terms = [
        LEGACY_LICENCES.get(classifier.removeprefix(prefix), "")
        for classifier in classifiers
        if classifier.startswith("License :: ") and classifier != "License :: OSI Approved"
    ]
    return " AND ".join(dict.fromkeys(terms)) if all(terms) else ""


def locked_licence(name: str, version: str) -> str | None:
    """Return an SPDX expression, an empty string for unknown, or None on lookup failure."""
    try:
        dist = distribution(name)
    except PackageNotFoundError:
        pass
    else:
        if dist.version == version and not dist.read_text("direct_url.json"):
            meta = dist.metadata
            if licence := metadata_licence(
                meta.get("License-Expression", ""),
                meta.get("License", ""),
                meta.get_all("Classifier") or [],
            ):
                return licence

    url = f"https://pypi.org/pypi/{quote(name, safe='')}/{quote(version, safe='')}/json"
    try:
        with urlopen(url, timeout=10) as response:  # noqa: S310 - fixed HTTPS origin
            info = json.load(response)["info"]
    except OSError, ValueError, KeyError, IncompleteRead:
        return None
    return metadata_licence(
        info.get("license_expression") or "",
        info.get("license") or "",
        info.get("classifiers") or [],
    )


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
    lookup = cache(locked_licence)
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
            source = row.get("source", {})
            if set(source) & {"editable", "virtual"}:
                continue
            name, version = row["name"], row["version"]
            dependency = f"{name}=={version}"
            spec = packages.get((group, name, version))
            licence = (
                spec.get("licence", "")
                if spec
                else declared.get(dependency, declared.get(name, ""))
            )
            if not licence and source.get("registry", "").rstrip("/") == PYPI:
                licence = lookup(name, version)
            if licence is None:
                problems.append(f"{dependency}: PyPI lookup failed, rerun the job")
                continue
            print(f"{path}: {dependency}: {licence or 'unknown'}")
            if not licence:
                problems.append(
                    f"{dependency}: could not determine Python dependency licence. "
                    "Record the verified SPDX expression in dependency-licences.toml."
                )
            elif not inproc_ok(licence):
                problems.append(f"{dependency}: Python dependency licence {licence} is disallowed")
    for problem in problems:
        print(problem, file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
