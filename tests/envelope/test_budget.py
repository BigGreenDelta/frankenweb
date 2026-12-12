"""The conversion deadline must stop the work and leave the parser usable."""

import os
import resource
import time
from functools import partial

import pytest

from frankenweb.envelope import budget


def test_limits_stop_the_parser_and_recover() -> None:
    pid = budget.run(os.getpid, 10)
    assert pid != os.getpid()
    soft, hard = budget.run(partial(resource.getrlimit, resource.RLIMIT_AS), 10)
    assert 0 < soft <= hard <= budget.ADDRESS_SPACE
    with pytest.raises(budget.LimitExceeded):
        budget.run(partial(time.sleep, 2), 0.05)
    assert budget.run(os.getpid, 10) != pid


def _memory_failure() -> None:
    raise MemoryError("synthetic page content")


def test_limit_log_names_only_the_failure_kind(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(budget.LimitExceeded):
        budget.run(_memory_failure, 10)
    assert "conversion stopped (MemoryError)" in caplog.text
    assert "synthetic page content" not in caplog.text
