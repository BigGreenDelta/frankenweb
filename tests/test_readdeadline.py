import socket
import time

import pytest

from frankenweb.readdeadline import deadline_reader


@pytest.fixture
def pair():
    a, b = socket.socketpair()
    yield a, b
    a.close()
    b.close()


def test_a_passed_deadline_is_a_timeout_not_another_error(pair):
    a, b = pair
    reader = deadline_reader(a, 0.2, 5)
    time.sleep(0.3)
    b.sendall(b"late\n")
    with pytest.raises(TimeoutError):  # what the stdlib handler catches and closes on
        reader.readline()


def test_a_silent_client_is_cut_at_the_deadline_not_the_per_read_timeout(pair):
    a, _b = pair
    reader = deadline_reader(a, 0.5, 10)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        reader.readline()
    assert time.monotonic() - started < 2


def test_reads_within_the_deadline_work_and_leave_the_plain_timeout(pair):
    a, b = pair
    a.settimeout(7)
    reader = deadline_reader(a, 5, 7)
    b.sendall(b"GET / HTTP/1.0\r\nHost: x\r\n\r\n")
    assert reader.readline() == b"GET / HTTP/1.0\r\n"
    assert reader.readline() == b"Host: x\r\n"
    assert a.gettimeout() == 7  # replies are written with the per-call timeout, not what was left
