"""The real compose stack: the settings site, the admin API socket and what can reach it.

Marker `container`: scripts/host-check.sh runs these; hosted CI skips them. They bring
up deploy/compose.yaml itself (copied byte for byte into a scratch project folder, so
./local is empty and the volumes are throwaway) with free host ports, then check:

- the published ports of every container in the project: web and settings only, on
  distinct host ports, and no admin port anywhere;
- the settings site answers through the admin socket (volume, uid and peer check);
- from inside the web container, where the router's fetchers run, the admin API is
  out of reach: no TCP port, the socket refuses root, and the router's own fetch of
  the old address fails.
"""

import json
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from test_container import IMAGE, runtime

pytestmark = pytest.mark.container

ROOT = Path(__file__).parent.parent
SOCKET = "/run/frankenweb-admin/admin.sock"


class Project:
    def __init__(self, workdir: Path) -> None:
        self.name = f"fwtest-{secrets.token_hex(4)}"
        self.dir = workdir
        shutil.copyfile(ROOT / "deploy" / "compose.yaml", workdir / "compose.yaml")
        (workdir / "local").mkdir()
        self.env = {**os.environ, "FW_IMAGE": IMAGE}

    def up(self) -> None:
        # Settings needs the same port inside and out for Host validation.
        # Let Compose bind both directly and retry only a publishing collision.
        for attempt in range(3):
            self.web_port, self.settings_port = map(
                str, secrets.SystemRandom().sample(range(10240, 65536), 2)
            )
            self.env.update(FW_PORT=self.web_port, FW_SETTINGS_PORT=self.settings_port)
            result = self.compose("up", "-d", check=False)
            if result.returncode == 0:
                return
            error = (result.stdout + result.stderr).lower()
            if attempt == 2 or not any(
                msg in error for msg in (b"address already in use", b"port is already allocated")
            ):
                result.check_returncode()
            self.compose("down", "--remove-orphans")

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            [runtime(), "compose", "-p", self.name, "-f", str(self.dir / "compose.yaml"), *args],
            cwd=self.dir,
            env=self.env,
            capture_output=True,
            check=check,
            timeout=900,
        )

    def container(self, service: str) -> str:
        out = subprocess.run(
            [
                runtime(),
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={self.name}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ],
            capture_output=True,
            check=True,
            text=True,
        ).stdout.split()
        assert len(out) == 1, (service, out)
        return out[0]

    def exec(self, service: str, *cmd: str, user: str | None = None) -> subprocess.CompletedProcess:
        who = ["--user", user] if user else []
        return subprocess.run(
            [runtime(), "exec", *who, self.container(service), *cmd],
            capture_output=True,
            text=True,
            timeout=120,
        )

    def page(self, path: str) -> tuple[int, str]:
        """A page of the site, asked from inside its own container (no host networking
        quirks), with the Host the default allowlist expects."""
        code = (
            "import sys, urllib.request, urllib.error\n"
            f"r = urllib.request.Request('http://127.0.0.1:{self.settings_port}{path}',"
            f" headers={{'Host': '127.0.0.1:{self.settings_port}'}})\n"
            "try:\n"
            "    with urllib.request.urlopen(r, timeout=10) as f:\n"
            "        print(f.status); sys.stdout.write(f.read().decode())\n"
            "except urllib.error.HTTPError as e:\n"
            "    print(e.code)\n"
        )
        done = self.exec("settings", "/opt/fw/bin/python", "-c", code)
        status, _, body = done.stdout.partition("\n")
        return int(status or 0), body


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    p = Project(tmp_path_factory.mktemp("compose"))
    try:
        p.up()
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            code, body = p.page("/engines")
            if code == 200 and "did not answer" not in body and "running" in body:
                break
            time.sleep(3)
        else:
            logs = p.compose("logs", check=False)
            raise AssertionError(f"the stack never came up:\n{(logs.stdout + logs.stderr)[-4000:]}")
        yield p
    finally:
        p.compose("down", "-v", "--remove-orphans", check=False)


def test_published_ports_come_from_compose_and_never_clash(project):
    bindings = {}
    for service in ("web", "settings"):
        raw = subprocess.run(
            [
                runtime(),
                "inspect",
                "-f",
                "{{json .HostConfig.PortBindings}}",
                project.container(service),
            ],
            capture_output=True,
            check=True,
            text=True,
        ).stdout
        bindings[service] = json.loads(raw) or {}
    assert set(bindings["web"]) == {"9555/tcp"}
    assert set(bindings["settings"]) == {f"{project.settings_port}/tcp"}
    host_ports = [int(b["HostPort"]) for svc in bindings.values() for v in svc.values() for b in v]
    assert sorted(host_ports) == sorted([int(project.web_port), int(project.settings_port)])
    for svc in bindings.values():
        for v in svc.values():
            assert all(b["HostIp"] in ("127.0.0.1", "") for b in v)
    assert "9556/tcp" not in json.dumps(bindings)


def test_settings_reaches_the_admin_api_through_the_socket(project):
    code, body = project.page("/engines")
    assert code == 200 and "did not answer" not in body
    who = project.exec("settings", "id", "-u")
    assert who.stdout.strip() not in ("", "0")
    code, body = project.page("/usage")
    assert code == 200 and "did not answer" not in body


def test_the_fetcher_side_cannot_reach_the_admin_api(project):
    # 1. No TCP listener for it in the web container's network namespace.
    probe = (
        "import socket\n"
        "for port in (9556,):\n"
        "    s = socket.socket(); s.settimeout(3)\n"
        "    print(s.connect_ex(('127.0.0.1', port)))\n"
    )
    done = project.exec("web", "/opt/fw/bin/python", "-c", probe)
    assert done.stdout.strip() != "0"
    # 2. The socket refuses the uid the launcher, the core and the engines run as.
    probe = (
        "import socket\n"
        "s = socket.socket(socket.AF_UNIX); s.settimeout(10)\n"
        f"s.connect({SOCKET!r})\n"
        "s.sendall(b'GET /v0/status HTTP/1.0\\r\\n\\r\\n')\n"
        "try:\n"
        "    print(repr(s.recv(100)))\n"
        "except ConnectionResetError:\n"
        "    print(repr(b''))\n"
    )
    done = project.exec("web", "/opt/fw/bin/python", "-c", probe)
    assert done.stdout.strip() == "b''", done.stdout + done.stderr
    # 3. The router's own fetcher, asked for the old address, gets nothing from it.
    done = project.exec("web", "fw", "fetch", "http://127.0.0.1:9556/v0/status", "--format", "json")
    assert '"generation"' not in done.stdout and "live_verify" not in done.stdout


def test_the_socket_directory_stays_roots_across_a_web_restart(project):
    """Whichever service mounted the fresh volume first, the launcher must find a
    directory it accepts after a restart."""
    for service in ("web", "settings"):
        done = project.exec(service, "stat", "-c", "%u %a", "/run/frankenweb-admin")
        assert done.stdout.split() == ["0", "755"], (service, done.stdout + done.stderr)
    project.compose("restart", "web")
    deadline = time.monotonic() + 120
    code, body = 0, ""
    while time.monotonic() < deadline:
        code, body = project.page("/engines")
        if code == 200 and "did not answer" not in body and "running" in body:
            break
        time.sleep(2)
    assert code == 200 and "did not answer" not in body, body[-2000:]
