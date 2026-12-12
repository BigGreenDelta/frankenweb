"""Static checks of the compose stack."""

import re
from pathlib import Path

COMPOSE = (Path(__file__).parent.parent / "deploy" / "compose.yaml").read_text()


def test_published_port_is_loopback_by_default():
    """F23: the fetch API is not open to the network unless the user widens it."""
    ports = re.findall(r'^\s*-\s*"([^"]+):9555"\s*$', COMPOSE, re.M)
    assert ports == ["${FW_BIND:-127.0.0.1}:${FW_PORT:-9555}"]


def test_no_core_dumps_in_the_web_service():
    """F2: second layer to PR_SET_DUMPABLE."""
    assert re.search(r"^\s*ulimits:\s*\n\s*core:\s*0\b", COMPOSE, re.M)


def test_the_web_service_runs_under_an_init():
    """S4.1: a reaper above the launcher. The launcher kills and reaps what a dead
    core leaves behind; init reaps whatever escapes it, such as browser children of a
    killed launcher."""
    web = re.search(r"^  web:\n((?:    .*\n|\s*\n)+)", COMPOSE, re.M)
    assert web, "no web service"
    assert re.search(r"^    init:\s*true\b", web.group(1), re.M)
