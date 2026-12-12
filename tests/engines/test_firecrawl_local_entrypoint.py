"""The firecrawl-local entrypoint, run against a stub binary that records what it got.

The entrypoint runs the `firecrawl-local` next to itself, so each test lays out
a folder like the image's /usr/local/bin: the entrypoint and a stub binary.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO / "engines" / "firecrawl-local" / "entrypoint.sh"

# Every shell the entrypoint may meet: dash in the Debian image, bash elsewhere.
SHELLS = [s for s in ("dash", "bash", "sh") if shutil.which(s)]

HOME = "/nonexistent/firecrawl-local"
EXPECTED_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": HOME,
    "TMPDIR": "/tmp",
    "LANG": "C.UTF-8",
    "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
    "FIRECRAWL_CLOUD": "off",
    "FIRECRAWL_LOCAL_BROWSER": "never",
    "FIRECRAWL_LOCAL_HOME": HOME,
    "FIRECRAWL_CLI_CREDENTIALS": f"{HOME}/no-login.json",
}
SERVE = ["--browser", "never", "serve", "--host", "127.0.0.1", "--port"]


@pytest.fixture
def bindir(tmp_path: Path) -> Path:
    """The entrypoint plus a fake firecrawl-local that writes its argv and environment."""
    folder = tmp_path / "bin"
    folder.mkdir()
    entry = folder / "firecrawl-local-entrypoint"
    shutil.copyfile(ENTRYPOINT, entry)
    entry.chmod(0o755)
    record = tmp_path / "record"
    binary = folder / "firecrawl-local"
    binary.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}.argv"\nenv > "{record}.env"\n')
    binary.chmod(0o755)
    return folder


@pytest.fixture(params=SHELLS)
def shell(request: pytest.FixtureRequest) -> str:
    return request.param


def run(
    bindir: Path, shell: str, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    base = {"PATH": "/usr/bin:/bin", "HOME": str(bindir.parent / "home")}
    return subprocess.run(
        [shell, str(bindir / "firecrawl-local-entrypoint"), *args],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def started(bindir: Path) -> bool:
    return (bindir.parent / "record.argv").exists()


def recorded(bindir: Path) -> tuple[list[str], dict[str, str]]:
    argv = (bindir.parent / "record.argv").read_text().splitlines()
    lines = (bindir.parent / "record.env").read_text().splitlines()
    env = dict(line.split("=", 1) for line in lines)
    for added_by_the_stub_shell in ("PWD", "OLDPWD", "SHLVL", "_"):
        env.pop(added_by_the_stub_shell, None)
    return argv, env


def test_starts_serve_on_loopback_with_browser_never(bindir: Path, shell: str) -> None:
    done = run(bindir, shell, {})
    assert done.returncode == 0, done.stderr
    argv, _ = recorded(bindir)
    assert argv == [*SERVE, "3002"]


def test_port_from_the_environment(bindir: Path, shell: str) -> None:
    done = run(bindir, shell, {"FIRECRAWL_LOCAL_PORT": "40123"})
    assert done.returncode == 0, done.stderr
    assert recorded(bindir)[0] == [*SERVE, "40123"]


def test_port_argument_wins(bindir: Path, shell: str) -> None:
    done = run(bindir, shell, {"FIRECRAWL_LOCAL_PORT": "40123"}, "--port", "40124")
    assert done.returncode == 0, done.stderr
    assert recorded(bindir)[0] == [*SERVE, "40124"]


def test_environment_is_fixed_whatever_the_caller_set(bindir: Path, shell: str) -> None:
    hostile = {
        "FIRECRAWL_CLOUD": "auto",
        "FIRECRAWL_LOCAL_BROWSER": "always",
        "FIRECRAWL_API_URL": "https://cloud.invalid",
        "FIRECRAWL_LOCAL_TOKEN": "t0ken",
        "FIRECRAWL_LOCAL_ALLOW_PRIVATE": "true",
        "FIRECRAWL_CLI_CREDENTIALS": "/somewhere/credentials.json",
        "FIRECRAWL_LOCAL_HOME": "/somewhere",
        "HOME": "/mnt/secrets",
        "HTTPS_PROXY": "http://proxy.invalid:8080",
        "https_proxy": "http://proxy.invalid:8080",
        "ALL_PROXY": "socks5://proxy.invalid:1080",
        "RUST_LOG": "trace",
        "LD_PRELOAD": "/tmp/evil.so",
    }
    done = run(bindir, shell, hostile)
    assert done.returncode == 0, done.stderr
    assert recorded(bindir)[1] == EXPECTED_ENV


def test_the_old_test_hook_is_ignored(bindir: Path, shell: str) -> None:
    done = run(bindir, shell, {"FIRECRAWL_LOCAL_ENTRYPOINT_BIN": "/bin/echo"})
    assert done.returncode == 0, done.stderr
    assert recorded(bindir)[0] == [*SERVE, "3002"]


def test_caller_path_cannot_replace_env(bindir: Path, shell: str, tmp_path: Path) -> None:
    fake = tmp_path / "fake"
    fake.mkdir()
    marker = tmp_path / "fake-env-ran"
    (fake / "env").write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    (fake / "env").chmod(0o755)
    done = run(bindir, shell, {"PATH": f"{fake}:/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr
    assert not marker.exists()
    assert recorded(bindir)[1] == EXPECTED_ENV


@pytest.mark.parametrize("key", ["fc-123", ""])
def test_refuses_any_api_key(bindir: Path, shell: str, key: str) -> None:
    done = run(bindir, shell, {"FIRECRAWL_API_KEY": key})
    assert done.returncode == 64
    assert "FIRECRAWL_API_KEY" in done.stderr
    assert not started(bindir)


@pytest.mark.parametrize("value", ["abc", "0", "65536", "99999999", "3002 --host 0.0.0.0", "-1"])
def test_refuses_a_bad_port_from_the_environment(bindir: Path, shell: str, value: str) -> None:
    done = run(bindir, shell, {"FIRECRAWL_LOCAL_PORT": value})
    assert done.returncode == 64, value
    assert not started(bindir)


@pytest.mark.parametrize("args", [["--port"], ["--port", ""], ["--port", "x1"], ["--port", "0"]])
def test_refuses_a_bad_port_argument(bindir: Path, shell: str, args: list[str]) -> None:
    done = run(bindir, shell, {}, *args)
    assert done.returncode == 64, args
    assert not started(bindir)


def test_allow_private_is_passed_on(bindir: Path, shell: str) -> None:
    done = run(bindir, shell, {}, "--allow-private")
    assert done.returncode == 0, done.stderr
    assert recorded(bindir)[0] == [*SERVE, "3002", "--allow-private"]


@pytest.mark.parametrize(
    "args",
    [["--host", "0.0.0.0"], ["--token", "x"], ["--browser", "auto"], ["mcp"], [""]],
)
def test_refuses_any_other_argument(bindir: Path, shell: str, args: list[str]) -> None:
    done = run(bindir, shell, {}, *args)
    assert done.returncode == 64
    assert not started(bindir)


def test_refuses_without_a_binary_next_to_it(bindir: Path, shell: str) -> None:
    (bindir / "firecrawl-local").unlink()
    done = run(bindir, shell, {})
    assert done.returncode == 64
    assert "next to this script" in done.stderr
