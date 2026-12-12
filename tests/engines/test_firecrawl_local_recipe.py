"""Static checks on the firecrawl-local container recipe. No container needed."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HERE = REPO / "engines" / "firecrawl-local"
CONTAINERFILE = (HERE / "Containerfile").read_text()
README = (HERE / "README.md").read_text()

# crates.io index `cksum` for firecrawl-local 0.1.1, and the Cargo.lock inside it.
CRATE_SHA256 = "5a0f837d8b3687aab45c6d4ad5c2dddf21849c883501e24145df4c32787be964"
CARGO_LOCK_SHA256 = "85fad694d1bbdf08fa2ebe1371a9b8072c017243da4eaeef688aa6e509168162"
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def build_args() -> dict[str, str]:
    return dict(re.findall(r"^ARG (\w+)=(\S+)$", CONTAINERFILE, re.M))


def from_lines() -> list[tuple[str, str | None]]:
    return [
        (image, stage)
        for image, stage in re.findall(r"^FROM (\S+)(?: AS (\w+))?$", CONTAINERFILE, re.M)
    ]


def test_every_base_image_is_pinned_by_digest() -> None:
    args = build_args()
    stages: set[str] = set()
    froms = from_lines()
    assert len(froms) == 3
    for image, stage in froms:
        ref = re.sub(r"\$\{(\w+)\}", lambda m: args[m.group(1)], image)
        assert ref == "scratch" or ref in stages or DIGEST.search(ref), ref
        if stage:
            stages.add(stage)
    assert [stage for _, stage in froms] == ["builder", "binary", "runtime"]


def test_runtime_is_the_default_stage() -> None:
    assert from_lines()[-1][1] == "runtime"


def test_crate_is_pinned_by_checksum_and_built_locked() -> None:
    args = build_args()
    assert args["CRATE_SHA256"] == CRATE_SHA256
    assert args["CARGO_LOCK_SHA256"] == CARGO_LOCK_SHA256
    assert "/crates/firecrawl-local/firecrawl-local-0.1.1.crate" in CONTAINERFILE
    run = CONTAINERFILE.split("AS builder", 1)[1].split("FROM ", 1)[0]
    # Both checks come before the build in the same RUN.
    crate_check = run.index('"${CRATE_SHA256}  firecrawl-local-0.1.1.crate" | sha256sum -c -')
    lock_check = run.index(
        '"${CARGO_LOCK_SHA256}  firecrawl-local-0.1.1/Cargo.lock" | sha256sum -c -'
    )
    assert crate_check < run.index("tar -xzf") < lock_check < run.index("cargo install")
    install = re.search(r"cargo install ([^\\\n]+)", CONTAINERFILE)
    assert install is not None
    assert "--locked" in install.group(1).split()


def test_needs_no_buildkit_only_syntax() -> None:
    # Plain podman, buildah and the legacy docker builder must all build it.
    assert not CONTAINERFILE.startswith("# syntax")
    instructions = "\n".join(
        line for line in CONTAINERFILE.splitlines() if not line.lstrip().startswith("#")
    )
    for flag in ("--checksum", "--chmod", "--mount", "--link"):
        assert flag not in instructions


def test_runtime_installs_no_packages() -> None:
    runtime = CONTAINERFILE.split("AS runtime", 1)[1]
    for tool in ("apt-get", "apt ", "curl", "wget"):
        assert tool not in runtime


def test_runtime_runs_the_entrypoint_as_non_root() -> None:
    runtime = CONTAINERFILE.split("AS runtime", 1)[1]
    assert re.search(r"^USER firecrawl$", runtime, re.M)
    assert 'ENTRYPOINT ["/usr/local/bin/firecrawl-local-entrypoint"]' in runtime
    assert "FIRECRAWL_CLOUD=off" in runtime
    assert "FIRECRAWL_API_KEY" not in runtime
    assert re.search(
        r"^HEALTHCHECK .*\n\s+CMD \[\"/usr/local/bin/firecrawl-local-healthcheck\"\]", runtime, re.M
    )


def test_no_port_is_published() -> None:
    # Loopback only: the image exposes nothing.
    assert not re.search(r"^EXPOSE", CONTAINERFILE, re.M)


def test_readme_records_the_same_pins() -> None:
    args = build_args()
    for name in ("RUST_IMAGE", "RUNTIME_IMAGE"):
        assert args[name].split("@", 1)[1] in README
    assert CRATE_SHA256 in README
    assert CARGO_LOCK_SHA256 in README


def test_scripts_are_plain_text_with_shebangs() -> None:
    for name, shell in (
        ("entrypoint.sh", "/bin/sh"),
        ("healthcheck.sh", "/bin/bash"),
        ("build.sh", "/bin/bash"),
    ):
        first = (HERE / name).read_text().splitlines()[0]
        assert first == f"#!{shell}", name


def test_store_layout_ships_the_launcher_next_to_the_binary() -> None:
    binary = CONTAINERFILE.split("AS binary", 1)[1].split("FROM ", 1)[0]
    assert "COPY entrypoint.sh /firecrawl-local-entrypoint" in binary
    assert "COPY healthcheck.sh /firecrawl-local-healthcheck" in binary
    runtime = CONTAINERFILE.split("AS runtime", 1)[1]
    # The entrypoint runs the firecrawl-local in its own folder.
    assert "/usr/local/bin/firecrawl-local\n" in runtime
    assert "/usr/local/bin/firecrawl-local-entrypoint\n" in runtime
    build = (HERE / "build.sh").read_text()
    for name in ("firecrawl-local", "firecrawl-local-entrypoint", "firecrawl-local-healthcheck"):
        assert name in build


def test_every_documented_route_starts_the_entrypoint() -> None:
    # The binary alone runs with the cloud hand-off on: the README never offers it
    # as a server argv.
    assert "{bin}/firecrawl-local-entrypoint --port {port}" in README
    for line in README.splitlines():
        if line.lstrip().startswith(("{bin}/firecrawl-local ", '"{bin}/firecrawl-local"')):
            raise AssertionError(f"README starts the binary directly: {line}")
    # Anywhere in a TOML list or argv either (pr6 re-review note 2).
    repo_toml = (HERE.parent.parent / "engines.toml").read_text()
    for text in (README, repo_toml):
        assert '"{bin}/firecrawl-local"' not in text
        assert "{bin}/firecrawl-local serve" not in text


def test_the_repo_entry_starts_the_entrypoint_and_passes_the_shape_check() -> None:
    import tomllib

    repo_toml = (HERE.parent.parent / "engines.toml").read_text()
    entry = tomllib.loads(repo_toml)["engines"]["firecrawl-local"]
    assert entry["run"]["args"][0] == "{bin}/firecrawl-local-entrypoint"
    assert entry["run"]["mode"] == "server" and entry["enabled"] is True
    assert entry["licence"].startswith("AGPL")
    block = README.split("## Locked server", 1)[1].split("```toml", 1)[1].split("```", 1)[0]
    assert tomllib.loads(block)["engines"]["firecrawl-local"] == entry


def test_readme_says_the_container_port_comes_from_the_env() -> None:
    # pr6 re-review note 3: the image health check reads FIRECRAWL_LOCAL_PORT only.
    assert "Set the port with `FIRECRAWL_LOCAL_PORT` in the container" in README
    assert "FIRECRAWL_LOCAL_PORT" in (HERE / "healthcheck.sh").read_text()


def test_lock_pins_inputs_and_matches_builder_manifest() -> None:
    import hashlib
    import tomllib

    from frankenweb.kinds import cargo

    lock = tomllib.loads((REPO / "engines.lock").read_text())["engines"][cargo.NAME]
    assert lock == cargo.lock_entry(REPO)
    assert lock["resolved"] == "firecrawl-local 0.1.1"
    assert "binary_sha256" not in lock
    args = build_args()
    assert args["RUST_IMAGE"] == lock["builder_image"]
    assert args["RUNTIME_IMAGE"] == lock["runtime_image"]
    assert lock["crate_sha256"] == CRATE_SHA256
    assert lock["cargo_lock_sha256"] == CARGO_LOCK_SHA256
    manifest = "".join(
        f"{hashlib.sha256((HERE / name).read_bytes()).hexdigest()}  {name}\n"
        for name in ("Containerfile", "entrypoint.sh", "healthcheck.sh", "build.sh")
    )
    assert hashlib.sha256(manifest.encode()).hexdigest() == lock["recipe_sha256"]
