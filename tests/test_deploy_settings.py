"""Static checks of the settings sidecar and the admin API in the compose stack.

No YAML library in the dev group, so this reads the file's simple block shape:
services at two spaces, their keys at four, list items at six.
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
COMPOSE = (ROOT / "deploy" / "compose.yaml").read_text()


def strip_comments(text: str) -> str:
    return "\n".join(re.sub(r"\s+#.*$|^\s*#.*$", "", line) for line in text.splitlines())


def services(text: str = COMPOSE) -> dict[str, str]:
    body = strip_comments(text).split("\nservices:\n", 1)[1]
    body = re.split(r"^\S", body, maxsplit=1, flags=re.M)[0]  # up to the next top-level key
    names = list(re.finditer(r"^  ([A-Za-z0-9_-]+):\s*$", body, re.M))
    out = {}
    for i, m in enumerate(names):
        end = names[i + 1].start() if i + 1 < len(names) else len(body)
        out[m.group(1)] = body[m.end() : end]
    return out


def items(block: str, key: str) -> list[str]:
    """The list under `key:` in a service block (flow or block style)."""
    m = re.search(rf"^    {key}:(.*)$", block, re.M)
    if not m:
        return []
    inline = m.group(1).strip()
    if inline.startswith("["):
        return [x.strip().strip("\"'") for x in inline.strip("[]").split(",") if x.strip()]
    out = []
    for line in block[m.end() :].splitlines()[1:]:
        if not line.strip():
            continue  # a comment-only line, stripped
        if not line.startswith("      "):
            break
        if line.strip().startswith("- "):
            out.append(line.strip()[2:].strip().strip("\"'"))
    return out


def test_parser_reads_the_stack():
    s = services()
    assert set(s) == {"engines-sync", "web", "settings"}
    assert items(s["web"], "ports") == ["${FW_BIND:-127.0.0.1}:${FW_PORT:-9555}:9555"]


def test_admin_api_is_never_published():
    text = strip_comments(COMPOSE)
    assert "network_mode" not in text, "host networking would put 9556 on the host"
    for name, block in services().items():
        for port in items(block, "ports"):
            assert "9556" not in port, (name, port)
        # long-syntax ports, expose ranges and published lists all stay off 9556
        assert not re.search(r"(published|target)\s*:\s*\"?9556", block), name
        assert not re.search(r"\b955[0-9]-95[6-9][0-9]\b", block), name


def test_every_published_port_is_loopback_by_default():
    for name, block in services().items():
        for port in items(block, "ports"):
            assert re.match(r"\$\{FW_[A-Z_]*BIND:-127\.0\.0\.1\}:", port), (name, port)


def test_settings_service_shape():
    s = services()["settings"]
    assert items(s, "ports") == ["${FW_SETTINGS_BIND:-127.0.0.1}:9560:9560"]
    assert re.search(r"^    image: \*image$", s, re.M), "pinned like the other services"
    cmd = items(s, "command")
    assert cmd[0] == "/opt/fw/bin/fw-settings"
    assert cmd[cmd.index("--admin-api") + 1] == "http://web:9556"
    assert cmd[cmd.index("--port") + 1] == "9560"
    # No volume: never the run volume (control.sock takes the token and flips),
    # never the store.
    assert "volumes:" not in s
    assert "/run/frankenweb" not in s and "/var/lib/frankenweb" not in s
    env = re.findall(r"^      ([A-Z_]+):", s, re.M)
    assert env == ["FW_SETTINGS_ORIGINS"]


def test_web_serves_the_admin_api_for_the_stack_only():
    cmd = items(services()["web"], "command")
    assert cmd[cmd.index("--admin-host") + 1] == "0.0.0.0"
    assert cmd[cmd.index("--admin-allow-host") + 1] == "web:9556"
    assert items(services()["web"], "ports") == ["${FW_BIND:-127.0.0.1}:${FW_PORT:-9555}:9555"]


def test_the_admin_api_and_the_site_import_the_standard_library_only():
    """The image installs the wheel with --no-deps: the launcher and the site must run
    without any third-party package."""
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        "before = set(sys.modules)\n"  # the interpreter's own start-up (sitecustomize)
        "import frankenweb.launcher, frankenweb.settings.server, frankenweb.admin.api\n"
        "third = sorted({m.split('.')[0] for m in set(sys.modules) - before}"
        " - set(sys.stdlib_module_names) - {'frankenweb', '__main__'})\n"
        "print(','.join(third))\n"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == ""


def test_fw_settings_entry_point_exists():
    text = (ROOT / "pyproject.toml").read_text()
    assert 'fw-settings = "frankenweb.settings.server:main"' in text
