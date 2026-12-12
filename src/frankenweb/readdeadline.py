"""A total deadline for reading one request, for the stdlib HTTP servers.

A per-read socket timeout alone lets a client keep a handler thread for as long as
it sends one byte before each timeout. This reader gives every recv only the time
left until one deadline per connection, so reading the request line, the headers
and the body together can never take longer than the deadline.
"""

import io
import socket
import time
from collections.abc import Buffer

REQUEST_DEADLINE_S = 30.0


class _DeadlineRaw(io.RawIOBase):
    def __init__(self, sock: socket.socket, deadline_s: float, per_read_s: float | None):
        self._sock = sock
        self._deadline = time.monotonic() + deadline_s
        self._per_read = per_read_s

    def readable(self) -> bool:
        return True

    def readinto(self, b: Buffer) -> int:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("request deadline passed")
        wait = left if self._per_read is None else min(left, self._per_read)
        self._sock.settimeout(wait)
        try:
            return self._sock.recv_into(b)
        finally:
            self._sock.settimeout(self._per_read)  # writes keep the plain per-call timeout


def deadline_reader(
    sock: socket.socket, deadline_s: float, per_read_s: float | None
) -> io.BufferedReader:
    """A buffered reader over `sock` that gives up once `deadline_s` has passed."""
    return io.BufferedReader(_DeadlineRaw(sock, deadline_s, per_read_s))
