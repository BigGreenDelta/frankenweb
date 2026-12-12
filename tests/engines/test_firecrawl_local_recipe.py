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
    assert f"--checksum=sha256:{CRATE_SHA256}" in CONTAINERFILE
    assert "/crates/firecrawl-local/firecrawl-local-0.1.1.crate" in CONTAINERFILE
    assert build_args()["CARGO_LOCK_SHA256"] == CARGO_LOCK_SHA256
    assert "sha256sum -c" in CONTAINERFILE
    install = re.search(r"cargo install ([^\\\n]+)", CONTAINERFILE)
    assert install is not None
    assert "--locked" in install.group(1).split()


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
