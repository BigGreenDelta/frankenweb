"""Check the release builder's Git context, metadata and credential handoff."""

import os
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/build-release-image.sh"


def test_release_uses_committed_context(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "tar.umask", "0077")
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    script = deploy / SCRIPT.name
    shutil.copy2(SCRIPT, script)
    containerfile = deploy / "Containerfile"
    containerfile.write_text("FROM scratch\n")
    git("add", "deploy")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "test")
    revision = git("rev-parse", "HEAD")
    containerfile.write_text("working tree change\n")
    (deploy / "untracked").touch()

    tools = tmp_path / "bin"
    tools.mkdir()
    stubs = {
        "buildctl": """
for arg; do
    case $arg in
        context=*) context=${arg#context=} ;;
        label:org.opencontainers.image.revision=*) label=${arg##*=} ;;
        type=docker,*) touch "${arg##*,dest=}" ;;
    esac
done
[[ $(cat "$context/deploy/Containerfile") == 'FROM scratch' ]]
[[ $(stat -c %a "$context/deploy") == 755 ]]
[[ $(stat -c %a "$context/deploy/Containerfile") == 644 ]]
[[ ! -e "$context/deploy/untracked" && $label == "$TEST_REVISION" ]]
""",
        "op": """
[[ $* == 'read --no-newline op://test/item/token' ]]
printf %s fixture
""",
        "crane": """
[[ $1 == push && -f $2 && $3 == "$FW_REGISTRY_REPO:$TEST_REVISION" && $4 == --image-refs ]]
[[ $(jq -r '.credHelpers["registry.example"]' "$DOCKER_CONFIG/config.json") == fw-release ]]
printf '%s' registry.example | docker-credential-fw-release get |
    jq -e '.Username == "test" and .Secret == "fixture"' >/dev/null
printf '%s@%s\n' "$FW_REGISTRY_REPO" "$TEST_DIGEST" >"$5"
""",
    }
    for name, code in stubs.items():
        path = tools / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + code)
        path.chmod(0o700)
    digest = "sha256:" + "a" * 64
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", str(script), revision],
        env={
            **os.environ,
            "BASH_ENV": "",
            "PATH": f"{tools}:{os.environ['PATH']}",
            "FW_REGISTRY_REPO": "registry.example/release/frankenweb",
            "FW_REGISTRY_USER": "test",
            "FW_REGISTRY_TOKEN_REF": "op://test/item/token",
            "TEST_REVISION": revision,
            "TEST_DIGEST": digest,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{digest}\n"
