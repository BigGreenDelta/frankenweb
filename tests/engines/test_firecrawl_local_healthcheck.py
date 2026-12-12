"""The firecrawl-local health check, run against a stub server."""

import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HEALTHCHECK = REPO / "engines" / "firecrawl-local" / "healthcheck.sh"

JSON = "application/json"
HEALTH = (200, JSON, b'{"status":"ok","engine":"firecrawl-local","version":"0.1.1"}')
CLOUD_ONLY = (
    501,
    JSON,
    json.dumps(
        {"success": False, "code": "CLOUD_ONLY", "error": "/v2/search runs on Firecrawl cloud"},
        separators=(",", ":"),
    ).encode(),
)
# What Firecrawl Local answers with FIRECRAWL_CLOUD=auto or search.
CROSS_SITE = (403, JSON, b'{"success":false,"code":"CROSS_SITE_REQUEST","error":"no"}')


def check(port: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(HEALTHCHECK), str(port)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_healthy_when_cloud_hand_off_is_off(serve_routes) -> None:
    served = serve_routes({("GET", "/health"): HEALTH, ("OPTIONS", "/v2/search"): CLOUD_ONLY})
    done = check(served.port)
    assert done.returncode == 0, done.stderr
    assert "cloud hand-off off" in done.stdout


def test_port_from_environment(serve_routes) -> None:
    served = serve_routes({("GET", "/health"): HEALTH, ("OPTIONS", "/v2/search"): CLOUD_ONLY})
    done = subprocess.run(
        ["bash", str(HEALTHCHECK)],
        env={"PATH": "/usr/bin:/bin", "FIRECRAWL_LOCAL_PORT": str(served.port)},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "options",
    [
        CROSS_SITE,
        (501, JSON, b'{"success":false,"code":"SOMETHING_ELSE"}'),
        (200, JSON, b'{"code":"CLOUD_ONLY"}'),
        (404, "text/plain", b""),
    ],
    ids=["cloud-on-403", "501-other-code", "200-cloud-only", "404"],
)
def test_unhealthy_unless_501_cloud_only(serve_routes, options) -> None:
    served = serve_routes({("GET", "/health"): HEALTH, ("OPTIONS", "/v2/search"): options})
    done = check(served.port)
    assert done.returncode == 1
    assert "cloud hand-off is not off" in done.stderr


@pytest.mark.parametrize(
    "health",
    [
        (200, JSON, b'{"status":"ok","engine":"something-else"}'),
        (500, JSON, b'{"status":"broken","engine":"firecrawl-local"}'),
    ],
    ids=["other-engine", "500"],
)
def test_unhealthy_when_health_is_wrong(serve_routes, health) -> None:
    served = serve_routes({("GET", "/health"): health, ("OPTIONS", "/v2/search"): CLOUD_ONLY})
    done = check(served.port)
    assert done.returncode == 1
    assert "/health" in done.stderr


def test_unhealthy_when_nothing_listens(port: int) -> None:
    done = check(port)
    assert done.returncode == 1
    assert "nothing listens" in done.stderr
