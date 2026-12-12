import os
import secrets as stdlib_secrets
import sys
from pathlib import Path

import pytest

from frankenweb import opreap, secrets


def test_frames_over_a_pipe():
    r, w = os.pipe()
    os.write(w, secrets.frame(b"ops_abc") + secrets.frame(b""))
    os.close(w)
    assert secrets.read_frame(r) == b"ops_abc"
    assert secrets.read_frame(r) == b""
    assert secrets.read_frame(r) is None
    os.close(r)


@pytest.mark.parametrize("raw", [b"", b"  \r\n", b"ops abc", "ops_é".encode(), b"x" * 20000])
def test_clean_token_rejects(raw):
    with pytest.raises(ValueError, match="not a service account token"):
        secrets.clean_token(raw)


def test_clean_token_strips_bom_and_newline():
    assert secrets.clean_token(b"\xef\xbb\xbfops_abc\r\n") == b"ops_abc"


def test_holder_puts_token_only_into_op_env(monkeypatch):
    monkeypatch.delenv(secrets.TOKEN_ENV, raising=False)
    h = secrets.TokenHolder()
    with pytest.raises(secrets.SessionLocked):
        h.op_env()
    h.set(b"ops_canary")
    env = h.op_env()
    assert env[secrets.TOKEN_ENV] == "ops_canary"
    assert os.environ.get(secrets.TOKEN_ENV) is None  # never put into our own environment
    h.set(None)
    assert not h.loaded


def test_op_daemon_does_not_outlive_the_call(tmp_path, monkeypatch):
    """op forks a daemon that inherits the token: run_op must not leave it running."""
    seen = tmp_path / "seen"
    fake = tmp_path / "op"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        f"open({str(seen)!r}, 'w').write(' '.join([os.environ['OP_CACHE'], *sys.argv[1:]]))\n"
        "print('ok')\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    before = set(opreap.children(os.getpid()))
    canary = f"ops_{stdlib_secrets.token_hex(16)}"  # unique: other workers run op fakes too
    h = secrets.TokenHolder()
    h.set(canary.encode())
    assert h.run_op(["whoami"]) == b"ok\n"
    assert seen.read_text().split() == ["false", "--cache=false", "whoami"]
    with_token = []
    for env in Path("/proc").glob("[0-9]*/environ"):
        try:
            if canary.encode() in env.read_bytes():
                with_token.append(env.parent.name)
        except OSError:
            pass
    assert with_token == []
    assert set(opreap.children(os.getpid())) == before


def test_op_timeout_is_reported(tmp_path, monkeypatch):
    fake = tmp_path / "op"
    fake.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(secrets, "OP_TIMEOUT_S", 1)
    h = secrets.TokenHolder()
    h.set(b"ops_canary")
    with pytest.raises(secrets.OpError, match="timed out"):
        h.run_op(["whoami"])


def test_holder_follows_pipe():
    r, w = os.pipe()
    h = secrets.TokenHolder()
    t = h.follow(r)
    os.write(w, secrets.frame(b"ops_one"))
    os.close(w)
    t.join(timeout=5)
    assert h.loaded


def test_read_refuses_non_op_refs():
    h = secrets.TokenHolder()
    h.set(b"ops_x")
    with pytest.raises(secrets.OpError):
        h.read("file:///etc/passwd")


def test_locked_wins_over_missing_op(monkeypatch):
    monkeypatch.setattr(secrets.shutil, "which", lambda _name: None)
    h = secrets.TokenHolder()
    with pytest.raises(secrets.SessionLocked):
        h.whoami()
    h.set(b"ops_x")
    with pytest.raises(secrets.OpError, match="not installed"):
        h.whoami()
