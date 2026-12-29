"""Firecrawl Local itself: the real binary through the entrypoint, and the image.

Nothing here reaches the internet: the documents come from a loopback server.

- Binary tests run when FIRECRAWL_LOCAL_TEST_BIN names a firecrawl-local 0.1.1
  binary (for example the one `build.sh` extracts). Skipped otherwise. The
  containers workflow runs them with the binary from the image it built.

Each run starts the server through the entrypoint with a hostile caller
environment (cloud on, a stub "cloud" URL, browser always, a foreign HOME) and
checks what the binary really got: /proc/<pid>/environ and /proc/<pid>/cmdline.
A blocked page (403 plus a bot check) must not reach the stub cloud; the same
page with the cloud on, without the entrypoint, must reach it (control).
- Container tests carry the `container` marker (deselected by default):
      uv run pytest -m container tests/engines
  FW_ENGINE picks podman (default) or docker; FW_IMAGE the image to test.
"""

import json
import os
import secrets
import select
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HERE = REPO / "engines" / "firecrawl-local"
ENTRYPOINT = HERE / "entrypoint.sh"
HEALTHCHECK = HERE / "healthcheck.sh"

TEST_BIN = os.environ.get("FIRECRAWL_LOCAL_TEST_BIN", "")
ENGINE = os.environ.get("FW_ENGINE", "podman")
IMAGE = os.environ.get("FW_IMAGE", "localhost/frankenweb-firecrawl-local:0.1.1")

needs_bin = pytest.mark.skipif(
    not (TEST_BIN and Path(TEST_BIN).is_file()),
    reason="set FIRECRAWL_LOCAL_TEST_BIN to a firecrawl-local 0.1.1 binary",
)

# What the binary must get from the entrypoint, whatever the caller set.
NOWHERE = "/nonexistent/firecrawl-local"
EXPECTED_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": NOWHERE,
    "TMPDIR": "/tmp",
    "LANG": "C.UTF-8",
    "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
    "FIRECRAWL_CLOUD": "off",
    "FIRECRAWL_LOCAL_BROWSER": "never",
    "FIRECRAWL_LOCAL_HOME": NOWHERE,
    "FIRECRAWL_CLI_CREDENTIALS": f"{NOWHERE}/no-login.json",
}


def serve_args(port: int) -> list[str]:
    return ["--browser", "never", "serve", "--host", "127.0.0.1", "--port", str(port)]


def hostile_env(cloud_url: str) -> dict[str, str]:
    return {
        "FIRECRAWL_CLOUD": "auto",
        "FIRECRAWL_API_URL": cloud_url,
        "FIRECRAWL_LOCAL_BROWSER": "always",
        "FIRECRAWL_LOCAL_TOKEN": "t0ken",
        "HOME": "/tmp",
        "HTTPS_PROXY": "http://127.0.0.1:9",
    }


def parse_environ(raw: bytes) -> dict[str, str]:
    pairs = (item.decode().split("=", 1) for item in raw.split(b"\0") if item)
    return {key: value for key, value in pairs}


def parse_cmdline(raw: bytes) -> list[str]:
    return [item.decode() for item in raw.split(b"\0") if item]


# No proxy from the environment: every request here is to 127.0.0.1.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def healthcheck(port: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(HEALTHCHECK), str(port)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


@contextmanager
def running_server(
    launch: Callable[[int], subprocess.Popen[str]], *, container_name: str = ""
) -> Generator[tuple[int, int]]:
    """Only contact a server after that launch reports a successful bind."""
    for port in secrets.SystemRandom().sample(range(10240, 65536), 3):
        proc = launch(port)
        try:
            assert proc.stderr is not None
            marker = f"firecrawl-local listening on http://127.0.0.1:{port}\n".encode()
            output = b""
            deadline = time.monotonic() + 30
            while marker not in output:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([proc.stderr], [], [], remaining)[0]:
                    pytest.fail(f"no startup message: {output!r}")
                chunk = os.read(proc.stderr.fileno(), 4096)
                if not chunk:
                    if b"Address already in use" in output:
                        break
                    pytest.fail(f"server exited before binding: {output!r}")
                output += chunk
            else:
                yield port, proc.pid
                return
        finally:
            if container_name:
                engine_run("rm", "-f", container_name)
            stop(proc)
    pytest.fail("three busy ports")


def test_running_server_retries_a_busy_port() -> None:
    attempts = []

    def launch(port: int) -> subprocess.Popen[str]:
        attempts.append(port)
        script = (
            "import sys; sys.exit('Address already in use')"
            if len(attempts) == 1
            else "import sys, time; "
            f"print('firecrawl-local listening on http://127.0.0.1:{port}', file=sys.stderr); "
            "time.sleep(60)"
        )
        return subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.PIPE, text=True)

    with running_server(launch) as (port, _):
        assert len(attempts) == 2
        assert attempts[0] != port == attempts[1]


def scrape(port: int, url: str) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v2/scrape",
        data=json.dumps({"url": url, "formats": ["markdown"]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with OPENER.open(request, timeout=60) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as error:  # a refused scrape still answers JSON
        return json.loads(error.read() or b"{}")


def assert_documents_scraped(port: int, documents, markers: dict[str, str]) -> None:
    for kind in ("docx", "pdf"):
        answer = scrape(port, f"{documents.base}/doc/fixture.{kind}")
        assert answer.get("success") is True, answer
        markdown = answer["data"]["markdown"]
        assert markers[kind] in markdown, markdown
        assert "quick brown fox" in markdown, markdown


def stop(proc: subprocess.Popen[str]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


# ---- the real binary on this machine, started through the entrypoint ----


@pytest.fixture
def bindir(tmp_path: Path) -> Path:
    """The store layout: the entrypoint next to (a link to) the binary under test."""
    folder = tmp_path / "bin"
    folder.mkdir()
    entry = folder / "firecrawl-local-entrypoint"
    shutil.copyfile(ENTRYPOINT, entry)
    entry.chmod(0o755)
    (folder / "firecrawl-local").symlink_to(TEST_BIN)
    return folder


def start_entrypoint(bindir: Path, env: dict[str, str], *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["sh", str(bindir / "firecrawl-local-entrypoint"), *args],
        env={"PATH": "/usr/bin:/bin", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.fixture
def served_binary(bindir: Path, cloud_stub) -> Iterator[tuple[int, int]]:
    """The entrypoint execs the binary, preserving its pid."""

    def launch(port: int) -> subprocess.Popen[str]:
        return start_entrypoint(
            bindir, hostile_env(cloud_stub.base), "--port", str(port), "--allow-private"
        )

    with running_server(launch) as server:
        yield server


@needs_bin
def test_binary_version() -> None:
    done = subprocess.run([TEST_BIN, "--version"], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "firecrawl-local 0.1.1"


@needs_bin
def test_binary_health_check_passes(served_binary: tuple[int, int]) -> None:
    done = healthcheck(served_binary[0])
    assert done.returncode == 0, done.stderr


@needs_bin
def test_binary_gets_exactly_the_fixed_env_and_argv(served_binary: tuple[int, int]) -> None:
    port, pid = served_binary
    environ = parse_environ(Path(f"/proc/{pid}/environ").read_bytes())
    assert environ == EXPECTED_ENV
    cmdline = parse_cmdline(Path(f"/proc/{pid}/cmdline").read_bytes())
    assert cmdline[1:] == [*serve_args(port), "--allow-private"]


@needs_bin
def test_binary_scrapes_docx_and_pdf(served_binary: tuple[int, int], documents, markers) -> None:
    assert_documents_scraped(served_binary[0], documents, markers)


@needs_bin
def test_binary_keeps_a_blocked_page_local(
    served_binary: tuple[int, int], blocked, cloud_stub
) -> None:
    answer = scrape(served_binary[0], f"{blocked.base}/blocked")
    assert "FROM-CLOUD" not in json.dumps(answer)
    assert blocked.hits == ["GET /blocked"]
    assert cloud_stub.hits == []


@needs_bin
@pytest.mark.parametrize("key", ["fc-not-a-real-key", ""])
def test_binary_refuses_to_start_with_a_key(bindir: Path, port: int, key: str) -> None:
    proc = start_entrypoint(bindir, {"FIRECRAWL_API_KEY": key}, "--port", str(port))
    _, err = proc.communicate(timeout=10)
    assert proc.returncode == 64
    assert "FIRECRAWL_API_KEY" in err


@needs_bin
@pytest.mark.parametrize("args", [["--token", "x"], ["--host", "0.0.0.0"], ["mcp"]])
def test_binary_entrypoint_refuses_other_arguments(
    bindir: Path, port: int, args: list[str]
) -> None:
    proc = start_entrypoint(bindir, {}, "--port", str(port), *args)
    try:
        _, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        stop(proc)
        pytest.fail(f"{args} started a server")
    assert proc.returncode == 64, err
    assert "unknown argument" in err


@needs_bin
def test_control_without_entrypoint_the_cloud_hand_off_is_on(
    tmp_path: Path, blocked, cloud_stub
) -> None:
    """Proves the probes above can fail: cloud auto, no entrypoint."""
    home = tmp_path / "home"
    home.mkdir()

    def launch(port: int) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [TEST_BIN, *serve_args(port), "--allow-private"],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(home),
                "FIRECRAWL_CLOUD": "auto",
                "FIRECRAWL_API_URL": cloud_stub.base,
                "FIRECRAWL_LOCAL_HOME": str(home / ".firecrawl-local"),
                "FIRECRAWL_CLI_CREDENTIALS": str(home / "no-login.json"),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    with running_server(launch) as (port, _):
        done = healthcheck(port)
        assert done.returncode == 1
        assert "403" in done.stderr
        answer = scrape(port, f"{blocked.base}/blocked")
        assert "FROM-CLOUD" in json.dumps(answer)
        assert cloud_stub.hits == ["POST /v2/scrape"]


# ---- the image ----


def engine_run(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run([ENGINE, *args], capture_output=True, text=True, timeout=120, check=check)


def engine_read(name: str, path: str) -> bytes:
    done = subprocess.run(
        [ENGINE, "exec", name, "cat", path], capture_output=True, timeout=60, check=True
    )
    return done.stdout


@pytest.fixture
def image() -> str:
    if not shutil.which(ENGINE):
        pytest.fail(f"{ENGINE} not found; set FW_ENGINE")
    if engine_run("image", "inspect", IMAGE).returncode != 0:
        pytest.fail(f"{IMAGE} not built; run engines/firecrawl-local/build.sh")
    return IMAGE


def wait_healthy(name: str, port: int) -> None:
    deadline = time.monotonic() + 30
    while healthcheck(port).returncode != 0:
        if time.monotonic() > deadline:
            logs = engine_run("logs", name)
            pytest.fail(f"never healthy: {logs.stdout} {logs.stderr}")
        time.sleep(0.5)


@contextmanager
def running_image(args: Callable[[int], list[str]]) -> Generator[tuple[str, int]]:
    # Host networking lets the image reach the loopback fixtures. Stay attached
    # so the bind message belongs to this container, even on a busy host.
    name = f"fw-fl-test-{secrets.token_hex(6)}"

    def launch(port: int) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [ENGINE, "run", "--rm", "--name", name, "--network", "host", *args(port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )

    with running_server(launch, container_name=name) as (port, _):
        yield name, port


@pytest.fixture
def container(image: str, cloud_stub) -> Iterator[tuple[str, int]]:
    env = [
        arg
        for key, value in hostile_env(cloud_stub.base).items()
        for arg in ("-e", f"{key}={value}")
    ]

    def args(port: int) -> list[str]:
        return ["-e", f"FIRECRAWL_LOCAL_PORT={port}", *env, image, "--allow-private"]

    with running_image(args) as (name, port):
        wait_healthy(name, port)
        yield name, port


@pytest.mark.container
def test_image_health_check_inside_container(container: tuple[str, int]) -> None:
    name, _ = container
    done = engine_run("exec", name, "/usr/local/bin/firecrawl-local-healthcheck")
    assert done.returncode == 0, done.stderr


@pytest.mark.container
def test_image_scrapes_docx_and_pdf(container: tuple[str, int], documents, markers) -> None:
    assert_documents_scraped(container[1], documents, markers)


@pytest.mark.container
def test_image_keeps_a_blocked_page_local(container: tuple[str, int], blocked, cloud_stub) -> None:
    answer = scrape(container[1], f"{blocked.base}/blocked")
    assert "FROM-CLOUD" not in json.dumps(answer)
    assert blocked.hits == ["GET /blocked"]
    assert cloud_stub.hits == []


@pytest.mark.container
def test_image_runs_as_non_root(container: tuple[str, int]) -> None:
    name, _ = container
    assert engine_run("exec", name, "id", "-u").stdout.strip() == "10001"


@pytest.mark.container
def test_image_binary_gets_exactly_the_fixed_env_and_argv(container: tuple[str, int]) -> None:
    # The entrypoint execs, so the binary is PID 1.
    name, port = container
    assert parse_environ(engine_read(name, "/proc/1/environ")) == EXPECTED_ENV
    assert parse_cmdline(engine_read(name, "/proc/1/cmdline")) == [
        "/usr/local/bin/firecrawl-local",
        *serve_args(port),
        "--allow-private",
    ]


@pytest.mark.container
@pytest.mark.parametrize("key", ["fc-not-a-real-key", ""])
def test_image_refuses_a_key(image: str, key: str) -> None:
    done = engine_run("run", "--rm", "--network", "none", "-e", f"FIRECRAWL_API_KEY={key}", image)
    assert done.returncode == 64
    assert "FIRECRAWL_API_KEY" in done.stderr


@pytest.mark.container
@pytest.mark.parametrize("args", [["--token", "x"], ["--host", "0.0.0.0"], ["mcp"]])
def test_image_refuses_other_arguments(image: str, args: list[str]) -> None:
    done = engine_run("run", "--rm", "--network", "none", image, *args)
    assert done.returncode == 64, done.stderr
    assert "unknown argument" in done.stderr


@pytest.mark.container
def test_image_control_cloud_on_without_entrypoint(image: str, blocked, cloud_stub) -> None:
    """Proves the container probes can fail: the binary alone, cloud auto."""

    def args(port: int) -> list[str]:
        return [
            "-e", "FIRECRAWL_CLOUD=auto", "-e", f"FIRECRAWL_API_URL={cloud_stub.base}",
            "--entrypoint", "/usr/local/bin/firecrawl-local",
            image, *serve_args(port), "--allow-private",
        ]  # fmt: skip

    with running_image(args) as (_, port):
        deadline = time.monotonic() + 30
        while True:
            done = healthcheck(port)
            if "nothing listens" not in done.stderr or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        assert done.returncode == 1
        assert "403" in done.stderr
        answer = scrape(port, f"{blocked.base}/blocked")
        assert "FROM-CLOUD" in json.dumps(answer)
        assert cloud_stub.hits == ["POST /v2/scrape"]
