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


def test_readme_lock_proposal_pins_inputs_not_the_binary() -> None:
    proposal = README.split("## Proposal for S1", 1)[1].split("\n## ", 1)[0]
    assert "PROPOSAL ONLY" in proposal
    lock = proposal.split("```toml", 2)[2].split("```", 1)[0]
    for field in ("kind", "resolved", "update", "builder_image", "runtime_image"):
        assert re.search(rf"^{field} = ", lock, re.M), field
    assert "binary_sha256" not in lock
    args = build_args()
    assert args["RUST_IMAGE"] in lock
    assert args["RUNTIME_IMAGE"] in lock
