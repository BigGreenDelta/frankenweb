"""Start and stop an `obscura serve` child for the spike.

The child gets its own HOME, XDG dirs and --storage-dir under a work dir, so
nothing lands in the user's home. The CDP token is made here in memory and
reaches the child only through its environment: Obscura reads it from
OBSCURA_CDP_TOKEN and has no stdin or file-descriptor option for it.
"""

import os
import secrets
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Obscura:
    binary: Path
    workdir: Path
    stealth: bool = True
    allow_private: bool = False
    token: bool = True
    extra: list[str] = field(default_factory=list)
    port: int = 0
    secret: str = ""
    proc: subprocess.Popen[bytes] | None = None
    log: BinaryIO | None = None

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.secret}"} if self.secret else {}

    def start(self, timeout_s: float = 30.0) -> None:
        self.workdir.mkdir(parents=True, exist_ok=True)
        home = self.workdir / "home"
        home.mkdir(exist_ok=True)
        ready = self.workdir / "ready"
        ready.unlink(missing_ok=True)
        self.port = free_port()
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local/share"),
        }
        if self.token:
            self.secret = secrets.token_urlsafe(32)
            env["OBSCURA_CDP_TOKEN"] = self.secret
        argv = [str(self.binary)]
        if self.stealth:
            argv.append("--stealth")
        if self.allow_private:
            argv.append("--allow-private-network")
        argv += [
            "serve",
            "--port",
            str(self.port),
            "--ready-file",
            str(ready),
            "--storage-dir",
            str(self.workdir / "storage"),
            "--quiet",
            *self.extra,
        ]
        self.log = (self.workdir / "obscura.log").open("ab")
        self.proc = subprocess.Popen(
            argv, env=env, stdout=self.log, stderr=self.log, cwd=self.workdir
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if ready.exists() and ready.read_text().strip():
                return
            if self.proc.poll() is not None:
                raise RuntimeError(f"obscura exited with {self.proc.returncode}")
            time.sleep(0.005)
        raise TimeoutError("obscura did not publish its ready file")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None
        if self.log:
            self.log.close()
            self.log = None

    def rss_mb(self) -> float:
        """Resident memory of the server and its worker children, in MB."""
        if not self.proc:
            return 0.0
        total = 0
        pids = [self.proc.pid]
        children = Path(f"/proc/{self.proc.pid}/task/{self.proc.pid}/children")
        if children.exists():
            pids += [int(p) for p in children.read_text().split()]
        for pid in pids:
            try:
                for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1])
            except OSError:
                pass
        return total / 1024

    def __enter__(self) -> Obscura:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


def env_binary(name: str) -> Path:
    """Path from an environment variable, which must point at an executable."""
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"set {name} to the obscura binary")
    path = Path(value)
    if not os.access(path, os.X_OK):
        raise SystemExit(f"{name}={value} is not executable")
    return path
