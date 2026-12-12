"""Static checks of deploy/Containerfile: users and the op uid gate."""

import re
from pathlib import Path

TEXT = (Path(__file__).parent.parent / "deploy" / "Containerfile").read_text()
FINAL = TEXT[TEXT.rindex("\nFROM ") :]  # the runtime stage


def _run_lines() -> list[str]:
    """Every shell command of the runtime stage's RUN steps, in order."""
    cmds: list[str] = []
    for block in re.findall(r"^RUN (.*?)(?<!\\)$", FINAL, re.M | re.S):
        cmds += [c.strip() for c in block.replace("\\\n", " ").split("&&")]
    return cmds


def test_the_image_runs_as_fw_not_root():
    users = re.findall(r"^USER (\S+)$", FINAL, re.M)
    assert users == ["fw"]
    assert FINAL.index("USER fw") > FINAL.rindex("RUN ")  # nothing after it runs as root
    assert "--uid 10001 --gid fw" in FINAL and "--uid 10002 --gid fwop" in FINAL


def test_op_is_setuid_to_fwop_and_only_fw_may_run_it():
    cmds = _run_lines()
    chown = cmds.index("chown fwop:fw /usr/local/bin/op")
    chmod = cmds.index("chmod 4750 /usr/local/bin/op")
    assert chmod > chown, "chown clears the setuid bit: chmod must come after it"
    assert not any(re.search(r"chmod \S+ /usr/local/bin/op", c) for c in cmds[chmod + 1 :])
    assert not any("/usr/local/bin/op" in c and "chown" in c for c in cmds[chmod + 1 :])


def test_ops_home_is_private_and_the_run_dir_belongs_to_fw():
    cmds = _run_lines()
    assert "chmod 0700 /home/fwop" in cmds
    assert "chmod 0700 /run/frankenweb" in cmds
    chown = next(c for c in cmds if c.startswith("chown fw:fw"))
    for d in ("/var/lib/frankenweb", "/var/cache/frankenweb", "/var/lib/frankenweb-data"):
        assert d in chown.split()
    assert "/run/frankenweb" in chown.split()
