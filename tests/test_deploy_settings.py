"""Static checks of the settings sidecar and the admin API in the compose stack.

No YAML library in the dev group, so this reads the file's simple block shape:
services at two spaces, their keys at four, list items at six.
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from frankenweb.settings import server as srv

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


VAR = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")


def render(env: dict[str, str] | None = None, text: str = COMPOSE) -> str:
    """Compose's own variable substitution: ${VAR:-default} and ${VAR}."""
    env = env or {}

    def sub(m: re.Match) -> str:
        return env.get(m.group(1)) or (m.group(2) or "")

    return VAR.sub(sub, text)


def test_settings_discovery_url_is_passed_to_web() -> None:
    url = "http://192.0.2.10:9561"
    stack = services(render({"FW_SETTINGS_URL": url}))
    assert f'FW_SETTINGS_URL: "{url}"' in stack["web"]
    assert "FW_SETTINGS_URL" not in stack["settings"]
    assert 'FW_SETTINGS_URL: ""' in services(render())["web"]


def host_ports(env: dict[str, str] | None = None) -> list[tuple[str, str, str]]:
    """(service, host address, host port) of every published port in the render."""
    out = []
    for name, block in services(render(env)).items():
        for port in items(block, "ports"):
            parts = port.split(":")
            if len(parts) == 2:
                parts = ["0.0.0.0", *parts]
            out.append((name, parts[0], parts[1]))
    return out


# The env the deploys use: the default, the staging web port, a moved settings port.
ENVS = [
    {},
    {"FW_PORT": "9560"},
    {"FW_PORT": "9560", "FW_SETTINGS_PORT": "9570"},
    {"FW_BIND": "0.0.0.0", "FW_SETTINGS_BIND": "0.0.0.0", "FW_PORT": "9560"},
]


def test_parser_reads_the_stack():
    s = services()
    assert set(s) == {"engines-sync", "web", "settings"}
    assert items(s["web"], "ports") == ["${FW_BIND:-127.0.0.1}:${FW_PORT:-9555}:9555"]


@pytest.mark.parametrize("env", ENVS, ids=lambda e: ",".join(f"{k}={v}" for k, v in e.items()))
def test_no_two_services_publish_one_host_port(env):
    ports = host_ports(env)
    assert {s for s, _, _ in ports} == {"web", "settings"}
    seen: dict[str, str] = {}
    for service, _addr, port in ports:
        # Same port on any two addresses also clashes once one of them is 0.0.0.0.
        assert port not in seen, f"{service} and {seen[port]} both publish host port {port}"
        seen[port] = service


def test_settings_port_moves_on_both_sides_together():
    """The site builds its default allowlist from the port it binds: the published
    port and the bound port must be one number, or every request gets a 403."""
    for env in ({}, {"FW_SETTINGS_PORT": "9570"}):
        block = services(render(env))["settings"]
        (port,) = items(block, "ports")
        _addr, host, container = port.split(":")
        cmd = items(block, "command")
        assert (
            host
            == container
            == cmd[cmd.index("--port") + 1]
            == env.get("FW_SETTINGS_PORT", str(srv.DEFAULT_PORT))
        )
    assert srv.DEFAULT_PORT not in (9555, 9560)  # the web port and the staging web port


def test_no_tcp_port_for_the_admin_api():
    text = strip_comments(COMPOSE)
    assert "network_mode" not in text, "host networking would share the web netns with the host"
    assert "9556" not in text
    assert "--admin-host" not in text and "--admin-api" not in text
    for name, block in services().items():
        assert "expose:" not in block, name


def test_every_published_port_is_loopback_by_default():
    for name, addr, port in host_ports():
        assert addr == "127.0.0.1", (name, port)


def test_settings_service_shape():
    s = services()["settings"]
    assert re.search(r"^    image: \*image$", s, re.M), "pinned like the other services"
    cmd = items(s, "command")
    assert cmd[0] == "/opt/fw/bin/fw-settings"
    assert cmd[cmd.index("--admin-socket") + 1] == "/run/frankenweb-admin/admin.sock"
    # Only the admin volume: never the run volume (control.sock takes the token and
    # flips), never the store.
    assert items(s, "volumes") == ["admin:/run/frankenweb-admin"]
    env = re.findall(r"^      ([A-Z_]+):", s, re.M)
    assert env == ["FW_SETTINGS_ORIGINS"]


def test_settings_runs_as_the_uid_the_admin_api_lets_in():
    s, w = services()["settings"], services()["web"]
    user = re.search(r'^    user: "([^"]+)"$', s, re.M)
    assert user, "settings must run as its own uid"
    cmd = items(w, "command")
    peer = cmd[cmd.index("--admin-peer-uid") + 1]
    assert user.group(1) == f"{peer}:{peer}"
    for env in ({}, {"FW_SETTINGS_UID": "70000"}):
        rendered = render(env)
        uid = items(services(rendered)["web"], "command")
        uid = uid[uid.index("--admin-peer-uid") + 1]
        assert uid.isdigit() and int(uid) not in (0, 1000)
        assert re.search(rf'^    user: "{uid}:{uid}"$', services(rendered)["settings"], re.M)


def test_web_serves_the_admin_api_on_the_shared_socket_only():
    w = services()["web"]
    cmd = items(w, "command")
    assert cmd[cmd.index("--admin-socket") + 1] == "/run/frankenweb-admin/admin.sock"
    assert "admin:/run/frankenweb-admin" in items(w, "volumes")
    assert "run:/run/frankenweb" in items(w, "volumes")
    assert items(w, "ports") == ["${FW_BIND:-127.0.0.1}:${FW_PORT:-9555}:9555"]
    # The admin volume holds the socket only; it is not the run volume.
    for name, block in services().items():
        if name not in ("web", "settings"):
            assert "admin:" not in block, name
    assert re.search(r"^  admin: \{\}", COMPOSE, re.M)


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


def test_the_image_owns_the_admin_socket_directory():
    """A fresh volume copies the image directory's owner and mode. Without it, podman
    may chown the volume to the uid of the first container that mounts it: settings,
    whose uid the launcher refuses as owner of the socket directory."""
    text = (ROOT / "deploy" / "Containerfile").read_text()
    final = text.rsplit("\nFROM ", 1)[1]
    assert "install -d -m 0755 -o root -g root /run/frankenweb-admin" in final
