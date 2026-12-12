"""Static checks of deploy/Containerfile and deploy/browser-node: users, the op uid
gate and the browser drop."""

import re
from pathlib import Path

DEPLOY = Path(__file__).parent.parent / "deploy"
TEXT = (DEPLOY / "Containerfile").read_text()
FINAL = TEXT[TEXT.rindex("\nFROM ") :]  # the runtime stage


def _run_lines() -> list[str]:
    """Every shell command of the runtime stage's RUN steps, in order."""
    cmds: list[str] = []
    for block in re.findall(r"^RUN (.*?)(?<!\\)$", FINAL, re.M | re.S):
        cmds += [c.strip() for c in block.replace("\\\n", " ").split("&&")]
    return cmds


def test_users_for_op_browsers_and_workers():
    assert "--uid 10001 --gid fw" in FINAL and "--uid 10002 --gid fwop" in FINAL
    cmds = _run_lines()
    assert "groupadd --system --gid 10003 fwworker" in cmds
    assert (
        "useradd --system --uid 10003 --gid fwworker --home-dir /home/fwworker"
        " --no-create-home --shell /usr/sbin/nologin fwworker" in cmds
    )
    assert "install -d -o fwop -g fwop -m 0700 /home/fwop/tmp" in cmds
    assert "chmod 0700 /home/fwop /home/fw" in cmds


def test_no_setuid_or_setgid_bits_anywhere():
    """Only root switches uids: a setuid binary would let a browser become fwop."""
    for c in _run_lines():
        assert not re.search(r"chmod\s+[0-7]*[2-7][0-7]{3}\b", c), c
        assert not re.search(r"chmod\s+\S*[ug]\+s", c), c


def test_the_launcher_runs_as_root_so_it_can_switch_uids():
    assert not re.search(r"^USER ", FINAL, re.M)


def test_browser_node_drops_to_fw_for_good():
    script = (DEPLOY / "browser-node").read_text()
    assert (
        "COPY --chmod=0755 deploy/browser-node /usr/local/libexec/frankenweb/browser-node" in FINAL
    )
    line = script[script.index("exec /usr/bin/env -i ") :]
    for flag in (
        "--reuid=fw",
        "--regid=fw",
        "--clear-groups",
        "--inh-caps=-all",
        "--bounding-set=-all",
        "--no-new-privs",
    ):
        assert flag in line, flag
    assert 'node="${1%/package/cli.js}/node"' in script


def test_the_image_has_playwrights_chromium_libraries_for_its_distro():
    """The list Playwright itself would install on debian13 (the image's distro),
    read from the playwright that uv.lock pins: a bump that needs more fails here."""
    import importlib.util

    spec = importlib.util.find_spec("playwright")
    assert spec and spec.origin
    bundle = Path(spec.origin).parent / "driver" / "package" / "lib" / "coreBundle.js"
    text = bundle.read_text(errors="replace")
    block = text[text.index('"debian13-x64": {') :]
    chromium = block[block.index("chromium: [") : block.index("]", block.index("chromium: ["))]
    wanted = set(re.findall(r'"([^"]+)"', chromium))
    assert len(wanted) > 10
    apt = next(
        b for b in re.findall(r"^RUN (.*?)(?<!\\)$", FINAL, re.M | re.S) if "apt-get install" in b
    )
    have = set(apt.replace("\\\n", " ").split())
    assert wanted <= have, sorted(wanted - have)
    assert "libatomic1" in have  # the driver's node
    assert "libgl1" in have  # native OpenCV import for OCR
    assert "trixie" in TEXT  # debian13
