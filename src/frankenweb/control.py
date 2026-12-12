"""Talking to the launcher (control.sock) and the core (core.sock) over unix sockets.

control.sock: one JSON line per request, one JSON line back. A "token"
request is followed by exactly `len` raw bytes. core.sock speaks plain HTTP.
"""

import http.client
import json
import os
import socket
import struct
from pathlib import Path
from typing import Any


class Unreachable(RuntimeError):
    pass


def peer_uid(s: socket.socket) -> int:
    pid_uid_gid = s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", pid_uid_gid)[1]


def check_peer(s: socket.socket) -> None:
    """The process behind the socket must be us (same uid) or root: never send the
    token to a socket someone else planted."""
    uid = peer_uid(s)
    if uid not in {os.getuid(), 0}:
        raise Unreachable(f"the socket is served by uid {uid}, not by us; refusing")


def call(sock_path: Path, cmd: dict[str, Any], payload: bytes = b"", timeout: float = 60) -> dict:
    if payload:
        cmd = {**cmd, "len": len(payload)}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            check_peer(s)
            s.sendall(json.dumps(cmd).encode() + b"\n" + payload)
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise Unreachable(f"launcher not reachable at {sock_path}") from exc
    if not buf:
        raise Unreachable("launcher closed the connection without an answer")
    return json.loads(buf)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = str(path)

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def core_request(
    sock_path: Path, method: str, path: str, body: dict | None = None, timeout: float = 120
) -> tuple[int, dict]:
    conn = _UnixHTTPConnection(sock_path, timeout)
    try:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"content-type": "application/json"} if data else {}
        try:
            conn.request(method, path, body=data, headers=headers)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise Unreachable(f"core not reachable at {sock_path}") from exc
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()
