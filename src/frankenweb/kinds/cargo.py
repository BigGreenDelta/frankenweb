"""The one supported Cargo recipe. Import a trusted local build at sync only.

The container builder checks the published crate and its native lock. Two
builds can differ, so the binary digest is local to the generation. The
entrypoint comes from the locked recipe, never from the build output.
"""

import re
import shutil
from pathlib import Path
from typing import Any

from ..paths import Paths
from ..util import sha256_bytes, sha256_file, tree_sha256

NAME = "firecrawl-local"
VERSION = "0.1.1"
RESOLVED = f"{NAME} {VERSION}"
ENTRY = "frankenweb.engines.firecrawl_local:FirecrawlLocal"
LAUNCHER = NAME + "-entrypoint"
RECIPE = "engines/firecrawl-local"
FILES = ("Containerfile", "entrypoint.sh", "healthcheck.sh", "build.sh")


def supported(table: dict[str, Any]) -> bool:
    """This is a fixed process boundary. No alternate commands, ports or environment."""
    return {k: v for k, v in table.items() if k != "enabled"} == {
        "kind": "cargo",
        "package": NAME,
        "version": VERSION,
        "path": RECIPE,
        "entry": ENTRY,
        "licence": "AGPL-3.0-only",
        "caps": ["pdf", "office_docs"],
        "cost": "free",
        "update": "strict",
        "run": {
            "mode": "server",
            "protocol": "firecrawl-v2",
            "args": ["{bin}/" + LAUNCHER, "--port", "{port}"],
        },
        "health": {"kind": "adapter"},
        "env_allow": [],
    }


def lock_entry(defaults: Path) -> dict[str, str]:
    recipe = defaults / RECIPE
    text = (recipe / "Containerfile").read_text()
    args = dict(re.findall(r"^ARG (\w+)=(\S+)$", text, re.M))
    digest = r"[0-9a-f]{64}"
    if (
        f"/{NAME}-{VERSION}.crate" not in text
        or any(
            not re.fullmatch(digest, args.get(k, "")) for k in ("CRATE_SHA256", "CARGO_LOCK_SHA256")
        )
        or any(
            not re.fullmatch(r"\S+@sha256:" + digest, args.get(k, ""))
            for k in ("RUST_IMAGE", "RUNTIME_IMAGE")
        )
    ):
        raise ValueError("firecrawl-local: unpinned recipe")
    manifest = "".join(f"{sha256_file(recipe / name)}  {name}\n" for name in FILES)
    return {
        "kind": "cargo",
        "resolved": RESOLVED,
        "update": "strict",
        "crate_sha256": args["CRATE_SHA256"],
        "cargo_lock_sha256": args["CARGO_LOCK_SHA256"],
        "builder_image": args["RUST_IMAGE"],
        "runtime_image": args["RUNTIME_IMAGE"],
        "recipe_sha256": sha256_bytes(manifest.encode()),
    }


def build_hash(paths: Paths, locked: dict[str, str]) -> str:
    """No local build is fine. A partial build or drift must never be blessed."""
    if lock_entry(paths.defaults) != locked:
        raise ValueError("firecrawl-local: recipe differs from the lock")
    source = paths.local / NAME
    if not source.exists() and not source.is_symlink():
        return ""
    if source.is_symlink() or any(
        (source / f).is_symlink() or not (source / f).is_file()
        for f in (NAME, NAME + ".sha256", "recipe.sha256")
    ):
        raise ValueError("firecrawl-local: invalid build directory")
    if (source / "recipe.sha256").read_text().strip() != locked["recipe_sha256"]:
        raise ValueError("firecrawl-local: rebuild from the locked recipe")
    digest = sha256_file(source / NAME)
    if (source / (NAME + ".sha256")).read_text().strip() != f"{digest}  {NAME}":
        raise ValueError("firecrawl-local: binary checksum mismatch")
    return digest


def install(paths: Paths, stage: Path, generation: Path, digest: str) -> dict[str, str]:
    """Stage inside the generation for atomic publication, rollback and GC."""
    dest = stage / NAME
    dest.mkdir()
    binary = dest / NAME
    shutil.copyfile(paths.local / NAME / NAME, binary)
    if sha256_file(binary) != digest:
        raise ValueError("firecrawl-local: binary changed during sync")
    entry = dest / LAUNCHER
    shutil.copyfile(paths.defaults / RECIPE / "entrypoint.sh", entry)
    for file in (binary, entry):
        file.chmod(0o755)
    return {
        "path": str((generation / NAME).absolute()),
        "tree_sha256": tree_sha256(dest),
        "binary_sha256": digest,
    }
