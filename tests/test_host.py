"""Checks against a running deploy, from another machine on the network.

CI skips them (marker `host`); scripts/host-check.sh runs them with
FW_HOST_URL set to the deploy's public address, e.g. http://<host>:9555.
"""

import json
import os
import urllib.request

import pytest

pytestmark = pytest.mark.host


@pytest.fixture
def base() -> str:
    url = os.environ.get("FW_HOST_URL", "").rstrip("/")
    if not url:
        pytest.skip("FW_HOST_URL is not set")
    return url


def test_health_names_the_live_generation(base):
    with urllib.request.urlopen(f"{base}/health", timeout=10) as r:  # noqa: S310
        doc = json.load(r)
    assert doc["ok"] is True
    assert len(doc["generation"]) == 16


def test_fetch_answers_from_the_network(base):
    body = json.dumps({"url": "https://example.com/", "format": ["markdown", "json"]}).encode()
    req = urllib.request.Request(  # noqa: S310
        f"{base}/v0/fetch",
        data=body,
        headers={"Content-Type": "application/json", "x-fw-client": "host-check"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310
        doc = json.load(r)
    assert doc["formats"] == ["markdown", "json"]
    assert "Example Domain" in doc["blocks"][0]
    assert json.loads(doc["blocks"][1])["status"] == "ok"
