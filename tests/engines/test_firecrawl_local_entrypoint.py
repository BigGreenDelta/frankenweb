"""The firecrawl-local entrypoint, run against a stub binary that records what it got."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO / "engines" / "firecrawl-local" / "entrypoint.sh"

# Every shell the entrypoint may meet: dash in the Debian image, bash elsewhere.
SHELLS = [s for s in ("dash", "bash", "sh") if shutil.which(s)]

ALLOWED_ENV = {
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "SSL_CERT_FILE",
    "FIRECRAWL_CLOUD",
    "FIRECRAWL_LOCAL_BROWSER",
    "FIRECRAWL_LOCAL_HOME",
    "FIRECRAWL_CLI_CREDENTIALS",
}


@pytest.fixture
def stub(tmp_path: Path) -> Path:
    """A fake firecrawl-local: writes its argv and environment, then exits 0."""
    record = tmp_path / "record"
    binary = tmp_path / "firecrawl-local"
    binary.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}.argv"\nenv > "{record}.env"\n')
    binary.chmod(0o755)
    return binary


def run(
    stub: Path, shell: str, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    base = {"PATH": "/usr/bin:/bin", "HOME": str(stub.parent / "home")}
    base["FIRECRAWL_LOCAL_ENTRYPOINT_BIN"] = str(stub)
    return subprocess.run(
        [shell, str(ENTRYPOINT), *args],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def recorded(stub: Path) -> tuple[list[str], dict[str, str]]:
    argv = (stub.parent / "record.argv").read_text().splitlines()
    env = dict(line.split("=", 1) for line in (stub.parent / "record.env").read_text().splitlines())
    env.pop("PWD", None)  # added by the stub's own shell
    env.pop("SHLVL", None)
    env.pop("_", None)
    return argv, env


@pytest.fixture(params=SHELLS)
def shell(request: pytest.FixtureRequest) -> str:
    return request.param


def test_starts_serve_on_loopback_with_browser_never(stub: Path, shell: str) -> None:
    done = run(stub, shell, {})
    assert done.returncode == 0, done.stderr
    argv, _ = recorded(stub)
    assert argv == ["--browser", "never", "serve", "--host", "127.0.0.1", "--port", "3002"]


def test_port_comes_from_the_environment(stub: Path, shell: str) -> None:
    done = run(stub, shell, {"FIRECRAWL_LOCAL_PORT": "40123"})
    assert done.returncode == 0, done.stderr
    argv, _ = recorded(stub)
    assert argv[-2:] == ["--port", "40123"]


def test_environment_is_an_allowlist_with_cloud_forced_off(stub: Path, shell: str) -> None:
    hostile = {
        "FIRECRAWL_CLOUD": "auto",
        "FIRECRAWL_LOCAL_BROWSER": "always",
        "FIRECRAWL_API_URL": "https://cloud.invalid",
        "FIRECRAWL_LOCAL_TOKEN": "t0ken",
        "FIRECRAWL_CLI_CREDENTIALS": "/somewhere/credentials.json",
        "FIRECRAWL_LOCAL_HOME": "/somewhere",
        "HTTPS_PROXY": "http://proxy.invalid:8080",
        "https_proxy": "http://proxy.invalid:8080",
        "ALL_PROXY": "socks5://proxy.invalid:1080",
        "RUST_LOG": "trace",
    }
    done = run(stub, shell, hostile)
    assert done.returncode == 0, done.stderr
    _, env = recorded(stub)
    assert set(env) == ALLOWED_ENV
    assert env["FIRECRAWL_CLOUD"] == "off"
    assert env["FIRECRAWL_LOCAL_BROWSER"] == "never"
    home = str(stub.parent / "home")
    assert env["HOME"] == home
    assert env["FIRECRAWL_LOCAL_HOME"] == f"{home}/.firecrawl-local"
    assert env["FIRECRAWL_CLI_CREDENTIALS"] == f"{home}/.firecrawl-local/no-login.json"


@pytest.mark.parametrize("key", ["fc-123", ""])
def test_refuses_any_api_key(stub: Path, shell: str, key: str) -> None:
    done = run(stub, shell, {"FIRECRAWL_API_KEY": key})
    assert done.returncode == 64
    assert "FIRECRAWL_API_KEY" in done.stderr
    assert not (stub.parent / "record.argv").exists()


@pytest.mark.parametrize("value", ["abc", "0", "65536", "99999999", "3002 --host 0.0.0.0", "-1"])
def test_refuses_a_bad_port(stub: Path, shell: str, value: str) -> None:
    done = run(stub, shell, {"FIRECRAWL_LOCAL_PORT": value})
    assert done.returncode == 64, value
    assert not (stub.parent / "record.argv").exists()


def test_allow_private_is_passed_on(stub: Path, shell: str) -> None:
    done = run(stub, shell, {}, "--allow-private")
    assert done.returncode == 0, done.stderr
    argv, _ = recorded(stub)
    assert argv[-1] == "--allow-private"


@pytest.mark.parametrize(
    "args", [["--host", "0.0.0.0"], ["--token", "x"], ["--browser", "auto"], ["mcp"]]
)
def test_refuses_any_other_argument(stub: Path, shell: str, args: list[str]) -> None:
    done = run(stub, shell, {}, *args)
    assert done.returncode == 64
    assert not (stub.parent / "record.argv").exists()
