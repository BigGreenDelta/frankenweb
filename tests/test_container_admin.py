"""The admin API and the settings site in the built image (marker `container`).

scripts/host-check.sh runs these; hosted CI skips them.
"""

import json
import subprocess
import time

import pytest
from test_container import Stack, rt_run

from frankenweb.admin.api import DEFAULT_PORT

pytestmark = pytest.mark.container


@pytest.fixture(scope="module")
def stack():
    s = Stack()
    try:
        s.up()
        yield s
    finally:
        s.down()


def test_admin_port_is_not_published(stack):
    bindings = json.loads(
        rt_run("inspect", "-f", "{{json .HostConfig.PortBindings}}", stack.tag).stdout
    )
    assert set(bindings or {}) == {"9555/tcp"}
    published = rt_run("port", stack.tag).stdout.decode()
    assert str(DEFAULT_PORT) not in published


def test_admin_api_answers_inside_the_container_on_loopback(stack):
    def health() -> subprocess.CompletedProcess:
        return stack.exec("curl", "-fsS", f"http://127.0.0.1:{DEFAULT_PORT}/v0/health", check=False)

    deadline = time.monotonic() + 30
    done = health()
    while done.returncode != 0 and time.monotonic() < deadline:
        time.sleep(1)
        done = health()
    assert json.loads(done.stdout) == {"ok": True}
    # The image's default command keeps it on loopback: the container's own
    # address does not answer.
    ip = stack.exec("hostname", "-i").stdout.decode().split()[0]
    other = stack.exec(
        "curl", "-fsS", "-m", "3", f"http://{ip}:{DEFAULT_PORT}/v0/health", check=False
    )
    assert other.returncode != 0


def test_settings_site_runs_from_the_image_venv(stack):
    done = stack.exec("/opt/fw/bin/fw-settings", "--help")
    assert b"--admin-api" in done.stdout
