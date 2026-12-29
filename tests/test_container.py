"""Checks against the built image. They need a container runtime and network.

The image workflow and scripts/host-check.sh run these `container` tests.
The stack here mirrors deploy/compose.yaml with throwaway
volumes: a one-shot engines sync, then the launcher.

    FW_TEST_IMAGE   image to test (default localhost/frankenweb:dev)
    FW_CONTAINER_RT podman or docker (default: whichever is on PATH, podman first)
"""

import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from typing import Literal

import pytest

from frankenweb import optool

pytestmark = pytest.mark.container

IMAGE = os.environ.get("FW_TEST_IMAGE", "localhost/frankenweb:dev")
MOUNTS = {
    "store": "/var/lib/frankenweb",
    "cache": "/var/cache/frankenweb",
    "data": "/var/lib/frankenweb-data",
    "run": "/run/frankenweb",
}
LICENCES = "/usr/share/doc/frankenweb/licences"


def runtime() -> str:
    rt = os.environ.get("FW_CONTAINER_RT") or shutil.which("podman") or shutil.which("docker")
    if not rt:
        pytest.skip("no container runtime")
    return rt


def rt_run(
    *args: str, stdin: bytes | None = None, check: bool = True
) -> subprocess.CompletedProcess:
    done = subprocess.run([runtime(), *args], input=stdin, capture_output=True, timeout=900)
    if check and done.returncode:
        tail = (done.stderr or done.stdout).decode(errors="replace")[-3000:]
        raise AssertionError(f"{' '.join(args[:3])}... exited {done.returncode}:\n{tail}")
    return done


class Stack:
    def __init__(self, caps: tuple[str, ...] = ("SYS_PTRACE",)) -> None:
        # SYS_PTRACE only so the canary scan can read /proc/<pid>/environ of processes
        # that hold the token: they are non-dumpable, which hides it from plain root.
        # A stack without it runs the core with the capabilities compose gives it.
        self.caps = caps
        self.tag = f"fwtest-{secrets.token_hex(4)}"
        self.volumes = {k: f"{self.tag}-{k}" for k in MOUNTS}
        self.url = ""
        self.bearer = secrets.token_hex(32)
        self.auth = {"Authorization": "Bearer " + self.bearer}

    def vol_args(self) -> list[str]:
        return [a for k, dest in MOUNTS.items() for a in ("-v", f"{self.volumes[k]}:{dest}")]

    def up(self, *command: str, label: Literal["core", "opuid", "browsers"]) -> None:
        started = time.monotonic()
        rt_run("run", "--rm", *self.vol_args(), IMAGE, "fw", "engines", "sync", "--locked")
        synced = time.monotonic()
        self._launch_and_wait(*command)
        ready = time.monotonic()
        # Local xdist workers share stderr under -s, but discard stdout.
        sys.stderr.write(
            f"stack setup {label} sync={synced - started:.3f}s "
            f"launcher_to_ready={ready - synced:.3f}s\n"
        )

    def _launch_and_wait(self, *command: str) -> None:
        rt_run(
            "run",
            "-d",
            "--init",
            *[a for cap in self.caps for a in ("--cap-add", cap)],
            "--name",
            self.tag,
            "-p",
            "127.0.0.1::9555",
            # Connect is the only sign-in. Nothing answers at this host, so op fails
            # once it tries; the configured session gives the core an op read to run.
            "-e",
            "FW_OP_CONNECT_HOST=https://connect.invalid",
            "-e",
            "SITE_SESSIONS=aliexpress=op://vault/item/storage_state",
            *self.vol_args(),
            IMAGE,
            *command,
        )
        # The bridge IP first: some hosts (WSL in mirrored mode) cannot reach their
        # own published ports. Rootless podman needs the published port instead.
        ips = (
            rt_run(
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                self.tag,
            )
            .stdout.decode()
            .split()
        )
        published = rt_run("port", self.tag, "9555").stdout.decode().split()[0]
        candidates = [f"http://{ip}:9555" for ip in ips] + [f"http://{published}"]
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if self.exec(
                "fw", "secrets", "load-mcp", stdin=self.bearer.encode(), check=False
            ).returncode:
                time.sleep(1)
                continue
            for url in candidates:
                try:
                    with urllib.request.urlopen(
                        urllib.request.Request(f"{url}/health", headers=self.auth), timeout=2
                    ) as r:  # noqa: S310
                        if r.status == 200:
                            self.url = url
                            return
                except OSError:
                    pass
            time.sleep(1)
        raise AssertionError(f"core never became healthy:\n{self.logs()}")

    def exec(
        self, *cmd: str, stdin: bytes | None = None, check: bool = True, opts: tuple[str, ...] = ()
    ) -> subprocess.CompletedProcess:
        """Run in the container as root with its capabilities; opts such as
        ("--user", "fw") or ("--privileged",) change that."""
        return rt_run("exec", "-i", *opts, self.tag, *cmd, stdin=stdin, check=check)

    def logs(self) -> str:
        done = rt_run("logs", self.tag, check=False)
        return (done.stdout + done.stderr).decode(errors="replace")

    def down(self) -> None:
        rt_run("rm", "-f", self.tag, check=False)
        rt_run("volume", "rm", "-f", *self.volumes.values(), check=False)


@pytest.fixture(scope="module")
def stack():
    s = Stack()
    try:
        s.up(label="core")
        yield s
    finally:
        s.down()


def test_the_image_has_no_1password_program():
    """It may not be passed on, so it is not in the image under any name."""
    find = (
        '! command -v op && test -z "$(find / -xdev -type f'
        " \\( -name op -o -name 'op.*' -o -name 'op_*' \\))\""
    )
    rt_run("run", "--rm", "--network", "none", IMAGE, "sh", "-c", find)
    notices = rt_run("run", "--rm", "--network", "none", IMAGE, "ls", LICENCES).stdout.split()
    assert notices == [b"mise.txt", b"uv.txt"]


def test_op_is_downloaded_for_connect_and_only_root_can_change_it(stack: Stack) -> None:
    folder = f"/var/lib/frankenweb/op/{optool.VERSION}"
    assert f"1Password CLI {optool.VERSION}: downloaded and checked" in stack.logs()
    drop = ["--clear-groups", "--bounding-set=-all", "--no-new-privs"]
    for user in ("fw", "fwworker", "fwop"):
        who = ["setpriv", f"--reuid={user}", f"--regid={user}", *drop]
        for path in (f"{folder}/op", folder, "/var/lib/frankenweb/op", "/var/lib/frankenweb"):
            assert stack.exec(*who, "test", "-w", path, check=False).returncode == 1, (user, path)
    # The op user runs it; the core finds it on its own PATH.
    run = ["env", "HOME=/home/fwop", f"{folder}/op", "--version"]
    who = ["setpriv", "--reuid=fwop", "--regid=fwop", *drop]
    assert stack.exec(*who, *run).stdout.decode().strip() == optool.VERSION
    code = """
import shutil
from pathlib import Path
for d in Path("/proc").glob("[0-9]*"):
    try:
        argv, env = ((d / f).read_bytes().split(b"\\0") for f in ("cmdline", "environ"))
    except OSError:
        continue
    if b"frankenweb.core" in argv:
        (path,) = [e[5:].decode() for e in env if e.startswith(b"PATH=")]
        print(shutil.which("op", path=path))
"""
    found = stack.exec("/opt/fw/bin/python", "-c", code).stdout.decode().split()
    assert found == [f"{folder}/op"]


def test_a_start_without_1password_settings_needs_no_op(stack: Stack) -> None:
    """The same synced store, no Connect and no network: the core comes up without op."""
    name = f"{stack.tag}-plain"
    probe = (
        "import time\n"
        "from frankenweb import control, paths\n"
        "sock = paths.resolve().core_sock\n"
        "for _ in range(90):\n"
        "    try:\n"
        "        code, body = control.core_request(sock, 'GET', '/health', timeout=2)\n"
        "        if code == 200 and body.get('ok'):\n"
        "            break\n"
        "    except control.Unreachable, OSError:\n"
        "        pass\n"
        "    time.sleep(1)\n"
        "else:\n"
        "    raise SystemExit('the core never became healthy')\n"
    )
    store = f"{stack.volumes['store']}:{MOUNTS['store']}"
    try:
        rt_run("run", "-d", "--init", "--network", "none", "--name", name, "-v", store, IMAGE)
        rt_run("exec", name, "/opt/fw/bin/python", "-c", probe)
        status = json.loads(rt_run("exec", name, "fw", "secrets", "status", check=False).stdout)
        assert status["connect"] == "off"
        done = rt_run("logs", name)
        assert b"1Password CLI" not in done.stdout + done.stderr
    finally:
        rt_run("rm", "-f", name, check=False)


def test_docling_in_synced_generation(stack: Stack) -> None:
    """The launcher's stdlib environment is separate from the installed parser."""
    probe = """
import time
from frankenweb import control, paths
sock = paths.resolve().core_sock
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    code, body = control.core_request(sock, "GET", "/v0/status", timeout=10)
    assert code == 200 and "doc_parser" in body["engines"]["docling"]
    if body["health"]["docling"]["ok"]:
        break
    time.sleep(0.5)
else:
    raise SystemExit("Docling did not become ready")
"""
    stack.exec("/opt/fw/bin/python", "-c", probe)


def test_private_readiness_command(stack):
    args = ("fw", "mcp-check", "--server", "http://127.0.0.1:9555/mcp")
    assert stack.exec(*args, stdin=b"wrong", check=False).returncode != 0
    generation = stack.exec(*args, stdin=stack.bearer.encode()).stdout.strip()
    assert len(generation) == 16 and int(generation, 16) >= 0


def test_fetch_answers_and_records_a_stats_row(stack):
    body = json.dumps({"url": "https://example.com/", "format": "markdown"}).encode()
    req = urllib.request.Request(  # noqa: S310 - local test stack
        f"{stack.url}/v0/fetch",
        data=body,
        headers={**stack.auth, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310
        text = r.read().decode()
    assert "Example Domain" in text
    rows = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:  # the recorder writes from a background thread
        rows = json.loads(stack.exec("fw", "stats", "--recent", "1").stdout)
        if rows:
            break
        time.sleep(0.5)
    assert rows[0]["domain"] == "example.com"
    assert rows[0]["status"] == "ok"
    health = json.loads(
        urllib.request.urlopen(
            urllib.request.Request(f"{stack.url}/health", headers=stack.auth), timeout=5
        ).read()
    )  # noqa: S310
    assert rows[0]["generation"] == health["generation"]


def test_token_leaves_no_trace(stack):
    """A canary token goes through load, op calls and lock; nothing may keep it."""
    canary = f"cn_CANARY{secrets.token_hex(16)}"
    stack.exec("fw", "secrets", "load", stdin=canary.encode())
    assert json.loads(stack.exec("fw", "secrets", "status").stdout)["sessions"] == "unlocked"
    # op reads the session with the canary (Connect does not answer; that is fine) and
    # may fork its daemon
    stack.exec("fw", "secrets", "status", "--check", check=False)
    procs = stack.exec(
        "sh", "-c", "for p in /proc/[0-9]*; do cat $p/environ $p/cmdline 2>/dev/null; done"
    ).stdout
    # FW_TOKEN_FD is only in the core's environment, and the core is non-dumpable.
    assert b"FW_TOKEN_FD=" in procs, "the scan could not read the core's environment"
    assert stack.bearer.encode() not in procs
    assert canary.encode() not in procs, "a process holds the token in its environment or argv"
    stack.exec("fw", "secrets", "lock")
    assert (
        json.loads(stack.exec("fw", "secrets", "status", check=False).stdout)["sessions"]
        == "locked"
    )

    leaks = []
    if canary in stack.logs() or stack.bearer in stack.logs():
        leaks.append("container log")
    if canary.encode() in rt_run("inspect", stack.tag).stdout:
        leaks.append("inspect output")
    found = (
        stack.exec(
            "sh",
            "-c",
            "grep -rlF --exclude-dir=proc --exclude-dir=sys --exclude-dir=dev -f - / || true",
            stdin=f"{canary}\n{stack.bearer}\n".encode(),
        )
        .stdout.decode()
        .split()
    )
    leaks += [f"file {f}" for f in found]
    assert leaks == []
    # op calls and core starts write no bytecode into the store: verify still passes
    done = stack.exec("fw", "engines", "verify", check=False)
    assert done.returncode == 0, done.stderr.decode()


def test_document_server_drops_privileges_in_image() -> None:
    """Exercise the actual setpriv and entrypoint with a stand-in that reports its uid."""
    probe = r"""
import os, shutil, subprocess, tempfile
from pathlib import Path
from frankenweb.documents import DocumentServer
from frankenweb.kinds import cargo
from frankenweb.util import tree_sha256
with tempfile.TemporaryDirectory() as temp:
    folder = Path(temp)
    folder.chmod(0o755)
    recipe = Path(os.environ["FW_DEFAULTS"]) / cargo.RECIPE
    shutil.copy(recipe / "entrypoint.sh", folder / cargo.LAUNCHER)
    binary = folder / cargo.NAME
    binary.write_text("#!/bin/sh\nexec /bin/cat /proc/self/status\n")
    binary.chmod(0o755)
    server = DocumentServer(folder, tree_sha256(folder))
    subprocess.run(server.child.make_argv(), env=server.child.make_env(), check=True, timeout=30)
"""
    out = rt_run("run", "--rm", "--network", "none", IMAGE, "/opt/fw/bin/python", "-c", probe)
    status = dict(line.split(":", 1) for line in out.stdout.decode().splitlines() if ":" in line)
    assert status["Uid"].split() == ["10003"] * 4
    assert status["Gid"].split() == ["10003"] * 4
    assert status["NoNewPrivs"].strip() == "1"
    assert all(int(status[key], 16) == 0 for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb"))
