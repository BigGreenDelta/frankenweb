"""Firecrawl Local itself: the real binary through the entrypoint, and the image.

Nothing here reaches the internet: the documents come from a loopback server.

- Binary tests run when FIRECRAWL_LOCAL_TEST_BIN names a firecrawl-local 0.1.1
  binary (for example the one `build.sh` extracts). Skipped otherwise.
- Container tests carry the `container` marker (deselected by default):
      uv run pytest -m container tests/engines
  FW_ENGINE picks podman (default) or docker; FW_IMAGE the image to test.
"""

import json
import os
import shutil
import subprocess
import time
import urllib.request
from collections.abc import Iterator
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


def wait_listening(port: int, proc: subprocess.Popen[str], seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(f"exited with {proc.returncode}: {out} {err}")
        try:
            with OPENER.open(f"http://127.0.0.1:{port}/health", timeout=2) as answer:
                if answer.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    pytest.fail(f"nothing answered on 127.0.0.1:{port} within {seconds} s")


def scrape(port: int, url: str) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v2/scrape",
        data=json.dumps({"url": url, "formats": ["markdown"]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with OPENER.open(request, timeout=60) as answer:
        return json.load(answer)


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
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def start_entrypoint(port: int, home: Path, env: dict[str, str]) -> subprocess.Popen[str]:
    """The entrypoint runs the firecrawl-local next to it: lay that out in a temp folder."""
    bindir = home.parent / "bin"
    bindir.mkdir(exist_ok=True)
    entry = bindir / "firecrawl-local-entrypoint"
    shutil.copyfile(ENTRYPOINT, entry)
    entry.chmod(0o755)
    if not (bindir / "firecrawl-local").exists():
        (bindir / "firecrawl-local").symlink_to(TEST_BIN)
    return subprocess.Popen(
        ["sh", str(entry), "--allow-private"],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "FIRECRAWL_LOCAL_PORT": str(port),
            **env,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.fixture
def served_binary(port: int, home: Path) -> Iterator[int]:
    # The caller asks for the cloud hand-off; the entrypoint must override it.
    proc = start_entrypoint(port, home, {"FIRECRAWL_CLOUD": "auto"})
    try:
        wait_listening(port, proc)
        yield port
    finally:
        stop(proc)


@needs_bin
def test_binary_version() -> None:
    done = subprocess.run([TEST_BIN, "--version"], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "firecrawl-local 0.1.1"


@needs_bin
def test_binary_health_check_passes(served_binary: int) -> None:
    done = healthcheck(served_binary)
    assert done.returncode == 0, done.stderr


@needs_bin
def test_binary_scrapes_docx_and_pdf(served_binary: int, documents, markers, home: Path) -> None:
    assert_documents_scraped(served_binary, documents, markers)
    # No cloud call was made: Firecrawl Local writes its install ID on the first one.
    assert not list(home.rglob("install-id"))


@needs_bin
def test_binary_refuses_to_start_with_a_key(port: int, home: Path) -> None:
    proc = start_entrypoint(port, home, {"FIRECRAWL_API_KEY": "fc-not-a-real-key"})
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 64
    assert "FIRECRAWL_API_KEY" in err


@needs_bin
def test_health_check_fails_when_the_cloud_hand_off_is_on(port: int, home: Path) -> None:
    """Without the entrypoint, cloud mode auto: the check must say no."""
    proc = subprocess.Popen(
        [TEST_BIN, "--browser", "never", "serve", "--host", "127.0.0.1", "--port", str(port)],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "FIRECRAWL_CLOUD": "auto",
            "FIRECRAWL_LOCAL_HOME": str(home / ".firecrawl-local"),
            "FIRECRAWL_CLI_CREDENTIALS": str(home / "no-login.json"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_listening(port, proc)
        done = healthcheck(port)
        assert done.returncode == 1
        assert "403" in done.stderr
    finally:
        stop(proc)
    assert not list(home.rglob("install-id"))


# ---- the image ----


def engine_run(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run([ENGINE, *args], capture_output=True, text=True, timeout=120, check=check)


@pytest.fixture
def image() -> str:
    if not shutil.which(ENGINE):
        pytest.fail(f"{ENGINE} not found; set FW_ENGINE")
    if engine_run("image", "inspect", IMAGE).returncode != 0:
        pytest.fail(f"{IMAGE} not built; run engines/firecrawl-local/build.sh")
    return IMAGE


@pytest.fixture
def container(image: str, port: int) -> Iterator[tuple[str, int]]:
    # Host network so the container's loopback is this test's loopback, the way
    # it shares the core's network namespace in the stack.
    name = f"fw-fl-test-{port}"
    started = engine_run(
        "run", "-d", "--rm", "--name", name, "--network", "host",
        "-e", f"FIRECRAWL_LOCAL_PORT={port}",
        "-e", "FIRECRAWL_CLOUD=auto",
        image, "--allow-private",
    )  # fmt: skip
    assert started.returncode == 0, started.stderr
    try:
        deadline = time.monotonic() + 30
        while healthcheck(port).returncode != 0:
            if time.monotonic() > deadline:
                logs = engine_run("logs", name)
                pytest.fail(f"never healthy: {logs.stdout} {logs.stderr}")
            time.sleep(0.5)
        yield name, port
    finally:
        engine_run("rm", "-f", name)


@pytest.mark.container
def test_image_health_check_inside_container(container: tuple[str, int]) -> None:
    name, _ = container
    done = engine_run("exec", name, "/usr/local/bin/firecrawl-local-healthcheck")
    assert done.returncode == 0, done.stderr


@pytest.mark.container
def test_image_scrapes_docx_and_pdf(container: tuple[str, int], documents, markers) -> None:
    name, port = container
    assert_documents_scraped(port, documents, markers)
    found = engine_run("exec", name, "find", "/home/firecrawl", "-name", "install-id")
    assert found.stdout.strip() == ""


@pytest.mark.container
def test_image_runs_as_non_root(container: tuple[str, int]) -> None:
    name, _ = container
    assert engine_run("exec", name, "id", "-u").stdout.strip() == "10001"


@pytest.mark.container
def test_image_environment_has_no_key_and_cloud_off(container: tuple[str, int]) -> None:
    name, _ = container
    # The entrypoint execs, so the binary is PID 1: its environment as the kernel holds it.
    environ = engine_run("exec", name, "cat", "/proc/1/environ")
    assert environ.returncode == 0, environ.stderr
    pairs = dict(item.split("=", 1) for item in environ.stdout.split("\0") if item)
    assert pairs["FIRECRAWL_CLOUD"] == "off"
    assert "FIRECRAWL_API_KEY" not in pairs


@pytest.mark.container
def test_image_refuses_a_key(image: str) -> None:
    done = engine_run("run", "--rm", "-e", "FIRECRAWL_API_KEY=fc-not-a-real-key", image)
    assert done.returncode == 64
    assert "FIRECRAWL_API_KEY" in done.stderr


@pytest.mark.container
def test_image_health_check_fails_with_cloud_on(image: str, port: int) -> None:
    name = f"fw-fl-test-auto-{port}"
    started = engine_run(
        "run", "-d", "--rm", "--name", name, "--network", "host",
        "-e", "FIRECRAWL_CLOUD=auto",
        "--entrypoint", "/usr/local/bin/firecrawl-local",
        image, "--browser", "never", "serve", "--host", "127.0.0.1", "--port", str(port),
    )  # fmt: skip
    assert started.returncode == 0, started.stderr
    try:
        deadline = time.monotonic() + 30
        while True:
            done = healthcheck(port)
            if "nothing listens" not in done.stderr or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        assert done.returncode == 1
        assert "403" in done.stderr
    finally:
        engine_run("rm", "-f", name)
