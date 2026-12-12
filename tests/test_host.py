"""Check a running deploy with FW_HOST_URL set and bearer bytes on stdin."""

import json
import os
import sys

import pytest

from frankenweb import hardening
from frankenweb.mcp import probe

pytestmark = pytest.mark.host


def test_authenticated_deploy() -> None:
    base = os.environ.get("FW_HOST_URL")
    if not base:
        pytest.skip("FW_HOST_URL is not set")
    hardening.no_dumps()
    token = sys.stdin.buffer.read(probe.MAX_TOKEN + 1)
    probe.check(base, token)
    status, doc = probe.fetch(
        base, token, {"url": "https://example.com/", "format": ["markdown", "json"]}
    )
    assert status == 200
    assert doc["formats"] == ["markdown", "json"]
    assert "Example Domain" in doc["blocks"][0]
    assert json.loads(doc["blocks"][1])["status"] == "ok"
