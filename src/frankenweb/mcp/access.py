"""The launcher sends a verifier to the live Core over a private socket pair.

Only the control command consumes raw bearer bytes. Neither process needs
to retain them. A launcher lifetime has a single principal, independent of
the Connect token. A new launcher starts closed.
"""

import hashlib
import hmac
import os
import socket
import threading

from ..secrets import MAX_TOKEN, clean_token, frame, read_frame, wipe

FD = "FW_MCP_BEARER_FD"


def verifier(token: bytes) -> bytes:
    return hashlib.sha256(b"Bearer " + clean_token(token)).digest()


class Handoff:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.digest: bytes | None = None
        self.sender: socket.socket | None = None
        self.fd: int | None = None

    def open(self) -> int:
        with self.lock:
            self._disconnect()
            self.sender, child = socket.socketpair()
            self.sender.settimeout(5)
            # Initial frame, consumed before serving. Only live updates need
            # an acknowledgement. pass_fds grants access to this child alone.
            self.sender.sendall(frame(self.digest or b""))
            self.fd = child.detach()
            return self.fd

    def load(self, conn: socket.socket, size: int, rest: bytes) -> bool:
        if type(size) is not int or not 0 < size <= MAX_TOKEN or len(rest) > size:
            return False
        buf = bytearray(rest)
        try:
            while len(buf) < size:
                part = conn.recv(size - len(buf))
                if not part:
                    return False
                buf.extend(part)
            digest = verifier(bytes(buf))
        finally:
            wipe(buf)
        with self.lock:
            if self.digest and not hmac.compare_digest(digest, self.digest):
                return False
            if not self.sender:
                return False
            # Stage, confirm, then pin only after the Core reports application.
            # A delayed reader must never activate an abandoned first load.
            try:
                self.sender.sendall(frame(digest))
                if self.sender.recv(1) == b"P":
                    self.sender.sendall(b"C")
                    if self.sender.recv(1) == b"1":
                        self.digest = digest
                        return True
            except OSError:
                pass
            # Discard even a late acknowledgement. EOF relocks the live
            # listener. Only a previously verified pin survives the restart.
            self._disconnect()
            return False

    def _disconnect(self) -> None:
        if self.sender:
            self.sender.close()
            self.sender = None
        self.fd = None

    def close(self) -> None:
        with self.lock:
            self._disconnect()
            self.digest = None


class AccessKey:
    def __init__(self, digest: bytes | None = None) -> None:
        self.digest = digest

    def accepts(self, header: bytes) -> bool:
        expected = self.digest
        return bool(expected and hmac.compare_digest(expected, hashlib.sha256(header).digest()))

    @classmethod
    def receive(cls) -> AccessKey:
        if "MCP_BEARER_TOKEN" in os.environ:
            raise ValueError("Use fw secrets load-mcp to supply the bearer")
        fd = os.environ.pop(FD, None)
        if not fd:
            return cls()
        channel = socket.socket(fileno=int(fd))
        channel.set_inheritable(False)
        initial = read_frame(channel.fileno())
        if initial is None or len(initial) not in (0, 32):
            raise ValueError("Missing bearer handshake")
        key = cls(initial)

        def listen() -> None:
            with channel:
                try:
                    while (data := read_frame(channel.fileno())) and len(data) == 32:
                        channel.sendall(b"P")
                        if channel.recv(1) != b"C":
                            break
                        key.digest = data
                        channel.sendall(b"1")
                except OSError, ValueError:
                    pass
                finally:
                    key.digest = None

        threading.Thread(target=listen, name="access", daemon=True).start()
        return key
