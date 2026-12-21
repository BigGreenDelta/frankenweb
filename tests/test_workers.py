"""Worker mode with a fake worker: no network, no engine venv (the core's Python runs it)."""

import asyncio
import dataclasses
import fcntl
import json
import os
import pwd
import subprocess
import sys
import time
from pathlib import Path

import pytest

from frankenweb import supervisor
from frankenweb.engines.base import EngineContext, FetchOpts, SearchQuery, roles_of
from frankenweb.workers import client
from frankenweb.workers.client import (
    Rpc,
    Worker,
    WorkerDown,
    WorkerError,
    WorkerGone,
    WorkerSpec,
    WorkerTimeout,
)
from frankenweb.workers.engine import WorkerEngine, reply_from_json

SRC = str(Path(__file__).parent.parent / "src")
FAKE_DIR = str(Path(__file__).parent / "fake_worker")
CANARY = "canary-cookie-5f1e"


def _spec(tmp_path: Path, mode: str = "", **kw) -> WorkerSpec:
    allow = kw.pop("env_allow", ("PATH", "FAKE_MODE"))
    os.environ["FAKE_MODE"] = mode  # read by the fake at import (passes the allowlist)
    spec = WorkerSpec(
        name="fake",
        python=Path(sys.executable),
        module="fw_fake_worker",
        code_path=(SRC, FAKE_DIR),
        state_dir=tmp_path / "w",
        env_allow=tuple(allow),
        start_timeout_s=20.0,
        backoff_s=(0.05,),
        health_every_s=0.3,
        call_timeout_s=10.0,
    )
    return dataclasses.replace(spec, **kw)


@pytest.fixture(autouse=True)
def _fake_mode_env(monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "")
    monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", "1")  # no root here: workers run same-uid


def _wait_for(pred, timeout=20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except FileNotFoundError, ProcessLookupError:  # gone, or exiting while we read
        return False


def _started(spec: WorkerSpec) -> Worker:
    w = Worker(spec)
    w.start()
    assert _wait_for(lambda: w.state in ("up", "down")), w.status()
    return w


def _run(coro):
    return asyncio.run(coro)


# --- start, health, protocol -------------------------------------------------------


def test_worker_is_up_only_after_a_health_answer_and_answers_calls(tmp_path):
    w = _started(_spec(tmp_path))
    try:
        assert w.state == "up", w.status()
        assert w.health_detail == "fake mode normal"
        info = _run(w.call("engine_info", {}))
        assert info["pgid"] == info["pid"]  # its own process group
        assert info["pid"] == w.status()["pid"]
    finally:
        w.stop()


def test_worker_speaks_mcp_over_stdio(tmp_path):
    """The raw wire: newline-delimited JSON-RPC 2.0 with MCP's methods."""
    spec = _spec(tmp_path)
    w = Worker(spec)
    proc = supervisor.spawn(
        w._argv(), w._env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=str(tmp_path)
    )
    assert proc.stdin is not None and proc.stdout is not None
    stdin, stdout = proc.stdin, proc.stdout

    def ask(msg: dict) -> dict:
        stdin.write((json.dumps(msg) + "\n").encode())
        stdin.flush()
        return json.loads(stdout.readline())

    try:
        init = ask(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            }
        )
        assert init["id"] == 1 and init["result"]["protocolVersion"] == "2025-06-18"
        assert init["result"]["capabilities"] == {"tools": {}}
        stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        assert ask({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {},
        }
        tools = ask({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})["result"]["tools"]
        assert sorted(t["name"] for t in tools) == [
            "engine_fetch",
            "engine_health",
            "engine_info",
            "engine_search",
        ]
        assert all(t["inputSchema"]["type"] == "object" for t in tools)
        call = ask(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "engine_health", "arguments": {}},
            }
        )["result"]
        assert call["isError"] is False and call["content"][0]["type"] == "text"
        assert json.loads(call["content"][0]["text"])["ok"] is True
        unknown = ask({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
        assert unknown["error"]["code"] == -32601
        bad = ask({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "x"}})
        assert bad["error"]["code"] == -32602
        stdin.write(b"not json\n")
        stdin.flush()
        assert json.loads(stdout.readline())["error"]["code"] == -32700
        old = ask({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}})
        assert old["result"]["protocolVersion"] == "2025-06-18"  # ours when not asked
    finally:
        supervisor.kill_group(proc, grace_s=1)


def test_library_prints_do_not_reach_the_protocol_or_logs(tmp_path, capfd):
    """Cover direct descriptor writes and Python streams during import and calls."""
    w = _started(_spec(tmp_path, "print"))
    try:
        assert w.state == "up", w.managed.last_error
        reply = _run(w.call("engine_fetch", {"url": "https://a.test/"}))
        assert reply["status"] == "ok"
        info = _run(w.call("engine_info", {}))
        assert info["fds"]["1"] == info["fds"]["2"] == os.devnull
    finally:
        w.stop()
    out, err = capfd.readouterr()
    assert "noise" not in out + err and "https://a.test/" not in out + err


def test_never_healthy_worker_goes_down(tmp_path):
    w = _started(_spec(tmp_path, "unhealthy", start_timeout_s=0.6, max_starts=2))
    try:
        assert w.state == "down"
        assert "never healthy" in w.managed.last_error
        assert w.managed.failed_starts == 2
    finally:
        w.stop()


# --- environment and process isolation -----------------------------------------------


def test_worker_env_is_an_allowlist_without_secrets(tmp_path, monkeypatch):
    for k, v in {
        "OP_SERVICE_ACCOUNT_TOKEN": "ops_canary",
        "FW_TOKEN_FD": "7",
        "MY_API_KEY": "k",
        "SEARXNG_PASSWORD": "p",
        "SITE_SESSIONS": "cookie-file",
        "SEARXNG_URL": "http://searx.test:8080",
        "NOT_ALLOWED": "x",
        "HOME": "/nonexistent-home",
        "PLAYWRIGHT_AUTO_INSTALL": "true",
    }.items():
        monkeypatch.setenv(k, v)
    allow = (
        "PATH",
        "FAKE_MODE",
        "SEARXNG_URL",
        "HOME",
        "PLAYWRIGHT_AUTO_INSTALL",
        "OP_SERVICE_ACCOUNT_TOKEN",
        "FW_TOKEN_FD",
        "MY_API_KEY",
        "SEARXNG_PASSWORD",
        "SITE_SESSIONS",
    )
    # An inheritable descriptor in the parent (as the core's token pipe is) must not
    # reach the worker.
    r, wfd = os.pipe()
    # F_DUPFD finds free inheritable descriptors atomically.
    hi_r, hi_w = fcntl.fcntl(r, fcntl.F_DUPFD, 60), fcntl.fcntl(wfd, fcntl.F_DUPFD, 60)
    w = _started(_spec(tmp_path, env_allow=allow))
    try:
        info = _run(w.call("engine_info", {}))
    finally:
        w.stop()
        for fd in (r, wfd, hi_r, hi_w):
            os.close(fd)
    env = info["env"]
    # LC_CTYPE: Python's own C-locale coercion (PEP 538) when no locale is passed.
    assert set(env) - {"LC_CTYPE"} == {
        "PATH",
        "FAKE_MODE",
        "SEARXNG_URL",
        "HOME",
        "PLAYWRIGHT_AUTO_INSTALL",
        "PYTHON_DOTENV_DISABLED",
    }
    assert env["SEARXNG_URL"] == "http://searx.test:8080"
    assert env["HOME"] == str(tmp_path / "w" / "home")  # ours, not the allowlisted one
    assert env["PLAYWRIGHT_AUTO_INSTALL"] == "false"
    assert str(hi_r) not in info["fds"] and str(hi_w) not in info["fds"]
    pipe_ids = {v for v in info["fds"].values() if v.startswith("pipe:")}
    assert len(pipe_ids) == 2  # its protocol stdin and stdout, nothing of the parent's
    assert info["fds"]["0"] == "/dev/null"  # the engine's own children never read the protocol
    assert info["cwd"] == str(tmp_path / "w" / "cwd")
    assert info["isolated"] == 1 and info["dont_write_bytecode"] == 1
    assert info["pycache_prefix"] == str(tmp_path / "w" / "no-pycache")
    assert "" not in info["sys_path"] and info["cwd"] not in info["sys_path"]
    assert not (tmp_path / "w" / "no-pycache").exists()
    assert oct((tmp_path / "w" / "home").stat().st_mode & 0o777) == "0o700"


def test_engine_env_drops_secret_names_even_when_allowed(monkeypatch):
    monkeypatch.setenv("OP_CONNECT_HOST", "x")
    monkeypatch.setenv("FW_STORE", "/s")
    monkeypatch.setenv("SOME_SESSION_ID", "s")
    monkeypatch.setenv("Lower_Token", "t")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("DB_PASSWD", "p")
    monkeypatch.setenv("PRIVATE_PEM", "k")
    monkeypatch.setenv("CLIENT_CERT", "c")
    monkeypatch.setenv("SEARXNG_URL", "https://user:pass@searx.test/")
    monkeypatch.setenv("PROXY_URL", "socks5://u@p.test:1080")
    monkeypatch.setenv("PLAIN_URL", "https://searx.test/?q=a@b")
    names = ("OP_CONNECT_HOST", "FW_STORE", "SOME_SESSION_ID", "Lower_Token", "LANG")
    names += ("DB_PASSWD", "PRIVATE_PEM", "CLIENT_CERT", "SEARXNG_URL", "PROXY_URL", "PLAIN_URL")
    env = supervisor.engine_env(names, {"HOME": "/h"})
    assert env == {"LANG": "C.UTF-8", "PLAIN_URL": "https://searx.test/?q=a@b", "HOME": "/h"}


def test_spawn_keeps_stdin_closed_by_default():
    proc = supervisor.spawn(
        [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"],
        {},
        stdout=subprocess.PIPE,
    )
    out, _ = proc.communicate(timeout=10)
    assert out.strip() == b"''"


def test_stop_kills_the_whole_group(tmp_path):
    w = _started(_spec(tmp_path))
    try:
        reply = _run(w.call("engine_fetch", {"url": "fake://grandchild"}))
        grandchild = int(reply["html"])
        worker_pid = w.status()["pid"]
        assert _alive(grandchild) and _alive(worker_pid)
    finally:
        w.stop()
    assert _wait_for(lambda: not _alive(grandchild), 10)
    assert not _alive(worker_pid)
    assert w.state == "stopped"


def test_a_crashed_worker_takes_its_children_with_it(tmp_path):
    """The worker exits on its own: the supervisor still kills its whole group, so a
    Chromium it started is not left behind."""
    w = _started(_spec(tmp_path))
    try:
        grandchild = int(_run(w.call("engine_fetch", {"url": "fake://grandchild"}))["html"])
        assert _alive(grandchild)
        with pytest.raises(WorkerGone):
            _run(w.call("engine_fetch", {"url": "fake://crash"}))
        assert _wait_for(lambda: not _alive(grandchild), 10)
    finally:
        w.stop()


# --- crash, restart, limits ----------------------------------------------------------------


def test_crash_mid_call_fails_at_once_and_the_worker_comes_back(tmp_path):
    w = _started(_spec(tmp_path))
    try:
        first_pid = w.status()["pid"]
        t0 = time.monotonic()
        with pytest.raises(WorkerGone):
            _run(w.call("engine_fetch", {"url": "fake://crash"}, 30.0))
        assert time.monotonic() - t0 < 5  # EOF fails the call, no wait for the timeout
        assert _wait_for(lambda: w.state == "up" and w.status()["pid"] not in (None, first_pid))
        assert w.managed.failed_starts == 1
        assert "exited with 9" in w.managed.last_error
        assert _run(w.call("engine_fetch", {"url": "https://a.test/"}))["status"] == "ok"
    finally:
        w.stop()


def test_failed_starts_trip_the_restart_limit_and_calls_fail_fast(tmp_path):
    w = _started(_spec(tmp_path, "crash_on_start", max_starts=3))
    try:
        assert w.state == "down"
        assert w.managed.failed_starts == 3
        assert "exited with 5" in w.managed.last_error
        t0 = time.monotonic()
        with pytest.raises(WorkerDown, match="is down: exited with 5"):
            _run(w.call("engine_info", {}))
        assert time.monotonic() - t0 < 0.5
    finally:
        w.stop()


def test_a_worker_that_keeps_crashing_after_health_goes_down(tmp_path):
    """Healthy, then killed, again and again: crashes count until the limit trips."""
    w = _started(_spec(tmp_path, max_starts=3, stable_s=60.0))
    try:
        kills = 0
        while kills < 10 and _wait_for(lambda: w.state in ("up", "down")) and w.state == "up":
            pid = w.status()["pid"]
            if pid:
                os.kill(pid, 9)
                kills += 1
            assert _wait_for(lambda: w.state != "up")
        assert kills == 3
        assert _wait_for(lambda: w.state == "down")
        assert w.managed.failed_starts == 3
    finally:
        w.stop()


def test_a_changed_wheel_is_a_failed_start(tmp_path):
    wheel = tmp_path / "core.whl"
    wheel.write_bytes(b"not the recorded wheel")
    spec = _spec(tmp_path, max_starts=2, code_path=(str(wheel), SRC, FAKE_DIR))
    spec = dataclasses.replace(spec, wheel_sha256="0" * 64)
    w = _started(spec)
    try:
        assert w.state == "down"
        assert "sha256" in w.managed.last_error
    finally:
        w.stop()
    good = _started(dataclasses.replace(spec, wheel_sha256=client.sha256_of(wheel)))
    try:
        assert good.state == "up", good.status()
    finally:
        good.stop()


# --- timeouts, errors, secrets ----------------------------------------------------------------


def test_a_timed_out_call_is_cancelled_in_the_worker(tmp_path):
    w = _started(_spec(tmp_path))
    try:
        with pytest.raises(WorkerTimeout):
            _run(w.call("engine_fetch", {"url": "fake://slow"}, 0.5))
        assert _wait_for(lambda: _run(w.call("engine_info", {}))["cancelled"] == 1, 5)
        assert w.state == "up"
    finally:
        w.stop()


def test_errors_carry_no_arguments(tmp_path, capfd):
    w = _started(_spec(tmp_path))
    try:
        with pytest.raises(WorkerError) as err:
            _run(w.call("engine_fetch", {"url": "fake://raise", "cookies": [{"v": CANARY}]}))
        assert str(err.value) == "engine error: ValueError"
        with pytest.raises(WorkerError, match="the engine says no"):
            _run(w.call("engine_fetch", {"url": "fake://engine-error"}))
    finally:
        w.stop()
    out, errs = capfd.readouterr()
    assert CANARY not in out and CANARY not in errs


# --- the RPC reader ---------------------------------------------------------------------------


def _talker(line: bytes | str) -> subprocess.Popen:
    """Answers the first frame with `line` (bytes, or a Python expression for one)."""
    line = repr(line) if isinstance(line, bytes) else line
    code = f"import sys,time; sys.stdin.readline(); sys.stdout.buffer.write({line}); "
    code += "sys.stdout.flush(); time.sleep(30)"
    return supervisor.spawn(
        [sys.executable, "-c", code], {}, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )


@pytest.mark.parametrize(
    ("line", "why"),
    [(b"x" * 5000 + b"\n", "frame over the limit"), (b"{oops\n", "not JSON")],
)
def test_a_worker_that_breaks_the_protocol_is_killed(line, why):
    proc = _talker(line)
    rpc = Rpc(proc, max_frame=1000)
    _rid, fut = rpc.request("ping", {}, 10.0)
    with pytest.raises(WorkerGone, match=why):
        fut.result(timeout=10)
    assert proc.wait(timeout=10) is not None
    with pytest.raises(WorkerGone):
        rpc.request("ping", {}, 10.0)


def test_answers_go_to_their_own_callers():
    code = (
        "import json,sys\n"
        "msgs=[json.loads(sys.stdin.readline()) for _ in range(2)]\n"
        "for m in reversed(msgs):\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'n':m['params']['n']}}))\n"
        "sys.stdout.flush(); sys.stdin.readline()\n"
    )
    proc = supervisor.spawn(
        [sys.executable, "-c", code], {}, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    rpc = Rpc(proc)
    try:
        _a, fa = rpc.request("x", {"n": 1}, 10.0)
        _b, fb = rpc.request("x", {"n": 2}, 10.0)
        assert fa.result(timeout=10)["result"]["n"] == 1
        assert fb.result(timeout=10)["result"]["n"] == 2
    finally:
        supervisor.kill_group(proc, grace_s=1)


# --- the engine roles over a worker ------------------------------------------------------------


class FakeEngine(WorkerEngine):
    MODULE = "fw_fake_worker"


def _engine(tmp_path: Path, **kw) -> FakeEngine:
    spec = _spec(tmp_path, **kw)
    return FakeEngine(EngineContext("fake", "1.0", {"worker": spec.as_dict()}), spec)


def test_worker_engine_plays_fetcher_and_searcher(tmp_path):
    async def go():
        e = _engine(tmp_path)
        assert roles_of(e) == ["fetcher", "searcher"]
        await e.start()
        try:
            await asyncio.to_thread(_wait_for, lambda: e.worker.state == "up")
            h = await e.health()
            assert h.ok and h.detail == "fake mode normal"
            r = await e.fetch(
                "https://a.test/p",
                FetchOpts(timeout_s=5, cookies=[{"name": "s", "value": CANARY}]),
            )
            assert r.status == "ok" and r.http_status == 200
            assert r.final_url == "https://a.test/p#final" and r.markdown == "hello"
            assert r.html == "<p>hello</p>" and r.content_type == "text/html"
            hits = await e.search(SearchQuery("q", limit=1))
            assert [h.url for h in hits] == ["https://example.org/1"]
            assert hits[0].rank == 1 and hits[0].title == "t1"
            bad = await e.fetch("fake://bad-status", FetchOpts(timeout_s=5))
            assert bad.status == "failed" and "bad field" in bad.error
        finally:
            await e.stop()

    _run(go())


def test_fetch_options_and_cookies_travel_in_the_call_body(tmp_path):
    async def go():
        e = _engine(tmp_path)
        await e.start()
        try:
            await asyncio.to_thread(_wait_for, lambda: e.worker.state == "up")
            data = await e.worker.call(
                "engine_fetch",
                {"url": "https://a.test/", "cookies": [{"value": CANARY}], "timeout_s": 3},
            )
            assert data["cookies"] == 1 and data["seen"]["timeout_s"] == 3
            info = await e.worker.call("engine_info", {})
            assert CANARY not in json.dumps(info)  # not in its env, argv or anywhere else
        finally:
            await e.stop()

    _run(go())


def test_worker_engine_fails_fast_when_the_worker_is_down(tmp_path):
    async def go():
        e = _engine(tmp_path, mode="crash_on_start", max_starts=1)
        await e.start()
        try:
            await asyncio.to_thread(_wait_for, lambda: e.worker.state == "down")
            t0 = time.monotonic()
            r = await e.fetch("https://a.test/", FetchOpts(timeout_s=30))
            assert time.monotonic() - t0 < 0.5
            assert r.status == "failed" and "is down" in r.error
            h = await e.health()
            assert not h.ok and "down" in h.detail
            with pytest.raises(WorkerDown):
                await e.search(SearchQuery("q"))
        finally:
            await e.stop()

    _run(go())


def test_engine_rejects_a_worker_spec_for_another_module(tmp_path):
    spec = _spec(tmp_path)
    with pytest.raises(ValueError, match="worker module"):
        FakeEngine(EngineContext("x", "1", {}), dataclasses.replace(spec, module="other"))


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"status": "fine"},
        {"status": "ok", "http_status": "200"},
        {"status": "ok", "http_status": True},
        {"status": "ok", "html": 5},
        {"status": "ok", "markdown": None},
        {"status": []},
        {"status": {"ok": 1}},
    ],
)
def test_reply_from_json_is_strict(data):
    r = reply_from_json("https://a.test/", data, 0.1)
    assert r.status == "failed" and r.final_url == "https://a.test/"


def test_reply_from_json_keeps_good_fields():
    r = reply_from_json(
        "https://a.test/",
        {"status": "not_found", "http_status": 404, "final_url": "https://a.test/x"},
        0.2,
    )
    assert (r.status, r.http_status, r.final_url, r.wall_s) == (
        "not_found",
        404,
        "https://a.test/x",
        0.2,
    )


# --- spec from a generation ------------------------------------------------------------------


def test_spec_for_uses_the_group_venv_and_the_store_wheel(tmp_path):
    doc = {
        "core_wheel": {"name": "frankenweb-0.1.0-py3-none-any.whl", "sha256": "ab" * 32},
        "groups": {"searxncrawl": {"venv": "/s/engines/group-searxncrawl/k"}},
        "engines": {
            "searxncrawl": {"run_mode": "worker", "group": "searxncrawl"},
            "http": {"run_mode": "inproc", "group": "core"},
        },
    }
    spec = client.spec_for(
        tmp_path / "s", tmp_path / "r", doc, "searxncrawl", "m", ("PATH", "SEARXNG_URL")
    )
    assert spec.python == Path("/s/engines/group-searxncrawl/k/bin/python")
    assert spec.code_path == (
        str(tmp_path / "s/cas/sha256/ab" / ("ab" * 32) / "frankenweb-0.1.0-py3-none-any.whl"),
    )
    assert spec.wheel_sha256 == "ab" * 32
    assert spec.state_dir == tmp_path / "r-workers" / "searxncrawl"
    with pytest.raises(ValueError, match="invalid worker id"):
        client.spec_for(tmp_path, tmp_path, doc, "../other", "m", ())
    assert WorkerSpec.from_dict(spec.as_dict()) == spec
    no_digest = {k: v for k, v in spec.as_dict().items() if k != "wheel_sha256"}
    with pytest.raises(KeyError, match="wheel_sha256"):
        WorkerSpec.from_dict(no_digest)
    with pytest.raises(ValueError, match="does not run as a worker"):
        client.spec_for(tmp_path, tmp_path, doc, "http", "m", ())


@pytest.mark.parametrize("code_path", [("src",), (SRC + ":/elsewhere",)], ids=["relative", "colon"])
def test_code_path_entries_must_be_absolute_and_single(tmp_path, code_path):
    """The worker runs in its own cwd: a relative entry would point somewhere else."""
    w = _started(_spec(tmp_path, code_path=code_path, max_starts=1))
    try:
        assert w.state == "down" and "code path" in w.managed.last_error
    finally:
        w.stop()


# --- the real searxncrawl worker module across the process boundary --------------------------

FAKE_CRAWLER = str(Path(__file__).parent / "fake_crawler")


def test_searxncrawl_engine_runs_its_worker_module_in_a_worker(tmp_path, monkeypatch):
    """frankenweb.workers.searxncrawl in a real worker process (a fake crawler package
    stands in for the pinned one): fetch, search and the refusals cross the pipe."""
    from frankenweb.engines import searxncrawl

    monkeypatch.setenv("SEARXNG_URL", "http://searx.test:8080")
    spec = dataclasses.replace(
        _spec(tmp_path),
        module=searxncrawl.MODULE,
        code_path=(SRC, FAKE_CRAWLER),
        env_allow=("PATH", "SEARXNG_URL"),
    )

    async def go():
        e = searxncrawl.Engine(EngineContext("searxncrawl", "0.33.2", {}), spec)
        await e.start()
        try:
            await asyncio.to_thread(_wait_for, lambda: e.worker.state in ("up", "down"))
            assert e.worker.state == "up", e.worker.managed.last_error
            assert (await e.health()).detail == "search providers: searxng"
            r = await e.fetch("https://a.test/page", FetchOpts(timeout_s=7))
            assert (r.status, r.http_status, r.final_url) == (
                "ok",
                200,
                "https://a.test/page?landed",
            )
            assert r.html == "<h1>Fake page</h1>" and "timeout 7" in r.markdown
            assert r.content_type == "text/html; charset=utf-8"
            limited = await e.fetch("https://a.test/page", FetchOpts(timeout_s=7, max_bytes=12))
            assert (limited.status, limited.http_status, limited.final_url) == (
                "too_large",
                200,
                r.final_url,
            )
            assert limited.html == limited.markdown == ""
            gone = await e.fetch("https://a.test/missing", FetchOpts(timeout_s=7))
            assert gone.status == "not_found" and gone.http_status == 404
            slow = await e.fetch("https://a.test/hang", FetchOpts(timeout_s=7))
            assert slow.status == "failed" and "timeout after 7" in slow.error
            proxied = await e.fetch("https://a.test/", FetchOpts(proxy="http://p.test:1"))
            assert proxied.status == "failed" and "proxy" in proxied.error
            bad = await e.fetch("file:///etc/passwd", FetchOpts())
            assert bad.status == "failed" and "http(s) url" in bad.error
            hits = await e.search(SearchQuery("kittens", limit=3))
            assert [h.url for h in hits] == [f"https://example.org/{i}" for i in (1, 2, 3)]
            assert hits[0].engine == "searxng" and hits[0].rank == 1
        finally:
            await e.stop()

    _run(go())


# --- review fixes: a wedged worker never blocks the core (F1) ----------------------------------


def test_a_worker_that_stops_reading_never_blocks_the_loop(tmp_path):
    """The engine hangs in a sync call, so the host stops reading its input, and a
    1 MiB call cannot go into the pipe. The core's event loop keeps running, the call
    fails by its deadline, and the wedged worker is killed and counted as a failed
    start (review probe P1)."""
    w = _started(_spec(tmp_path, health_every_s=60.0))
    try:
        first = w.status()["pid"]
        beats: list[float] = []

        async def go() -> float:
            async def heartbeat() -> None:
                while True:
                    beats.append(time.monotonic())
                    await asyncio.sleep(0.05)

            hb = asyncio.create_task(heartbeat())
            hang = asyncio.create_task(w.call("engine_fetch", {"url": "fake://hang"}, 1.0))
            await asyncio.sleep(0.3)
            t0 = time.monotonic()
            with pytest.raises((WorkerGone, WorkerTimeout)):
                await w.call("engine_fetch", {"url": "fake://ok", "pad": "a" * (1 << 20)}, 1.0)
            took = time.monotonic() - t0
            with pytest.raises((WorkerGone, WorkerTimeout)):
                await hang
            await asyncio.sleep(0.2)
            hb.cancel()
            return took

        took = _run(go())
        assert took < 2.5
        assert max(b - a for a, b in zip(beats, beats[1:], strict=False)) < 0.5  # never blocked
        assert _wait_for(lambda: w.state == "up" and w.status()["pid"] not in (None, first))
        assert w.managed.failed_starts == 1
        assert "stopped reading its input" in w.managed.last_error
    finally:
        w.stop()


def test_health_sees_a_wedged_worker(tmp_path):
    """No call is waiting: the health check's own frame finds the worker wedged."""
    w = _started(_spec(tmp_path, health_every_s=0.3, call_timeout_s=1.0))
    try:
        first = w.status()["pid"]
        _run(_fire_and_forget(w, "fake://hang"))
        assert _wait_for(lambda: w.status()["pid"] not in (None, first) and w.state == "up", 30)
        assert w.managed.failed_starts == 1
    finally:
        w.stop()


async def _fire_and_forget(w: Worker, url: str) -> None:
    with pytest.raises(WorkerTimeout):
        await w.call("engine_fetch", {"url": url}, 0.3)


def test_a_full_queue_breaks_the_channel_without_blocking():
    proc = supervisor.spawn(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        {},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    rpc = Rpc(proc, max_queue=1 << 16)
    t0 = time.monotonic()
    with pytest.raises(WorkerGone, match="queue full"):
        for _ in range(64):
            rpc.request("x", {"pad": "a" * 40_000}, 30.0)
    assert time.monotonic() - t0 < 1.0
    assert proc.wait(timeout=10) is not None


def test_a_frame_whose_caller_gave_up_is_never_sent(tmp_path):
    """A slow reader: the writer is still on a big frame when a later call is cancelled."""
    seen = tmp_path / "seen"
    code = (
        "import sys,time; time.sleep(1.5); out=open(sys.argv[1],'wb')\n"
        "for line in sys.stdin.buffer: out.write(line[:80] + b'\\n'); out.flush()\n"
    )
    proc = supervisor.spawn(
        [sys.executable, "-c", code, str(seen)], {}, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    rpc = Rpc(proc)
    try:
        rpc.request("big", {"pad": "a" * (1 << 18)}, 30.0)
        rid, _fut = rpc.request("given-up", {}, 30.0)
        rpc.cancel(rid, "timeout")
        rpc.request("last", {}, 30.0)
        assert _wait_for(lambda: seen.exists() and b'"last"' in seen.read_bytes(), 15)
        got = seen.read_bytes()
        assert b'"big"' in got and b'"given-up"' not in got
    finally:
        supervisor.kill_group(proc, grace_s=1)


# --- review fixes: malformed answers stay inside the contract (N1) -----------------------------


def test_a_deeply_nested_frame_is_a_protocol_break():
    proc = _talker('b"[" * 200_000 + b"]" * 200_000 + b"\\n"')
    rpc = Rpc(proc)
    _rid, fut = rpc.request("ping", {}, 10.0)
    with pytest.raises(WorkerGone, match="not JSON"):
        fut.result(timeout=10)
    assert proc.wait(timeout=10) is not None


def test_a_deep_frame_from_a_worker_kills_it_at_once(tmp_path):
    w = _started(_spec(tmp_path, health_every_s=60.0))
    try:
        first = w.status()["pid"]
        t0 = time.monotonic()
        with pytest.raises(WorkerGone, match="not JSON"):
            _run(w.call("engine_fetch", {"url": "fake://raw-deep"}, 10.0))
        assert time.monotonic() - t0 < 3
        assert _wait_for(lambda: w.state == "up" and w.status()["pid"] not in (None, first))
        assert "not JSON" in w.managed.last_error and w.managed.failed_starts == 1
    finally:
        w.stop()


def test_a_deeply_nested_tool_answer_is_a_worker_error():
    text = "[" * 200_000 + "]" * 200_000
    with pytest.raises(WorkerError, match="not JSON"):
        client.tool_answer({"result": {"content": [{"type": "text", "text": text}]}})


# --- review fixes: children that leave the group, SIGTERM to grandchildren (N2, N3) ------------


def test_stop_kills_a_detached_child(tmp_path):
    """Playwright starts Chromium with setsid: its own session and group."""
    w = _started(_spec(tmp_path))
    try:
        child = int(_run(w.call("engine_fetch", {"url": "fake://setsid"}))["html"])
        assert _alive(child) and os.getpgid(child) == child
    finally:
        w.stop()
    assert _wait_for(lambda: not _alive(child), 10)


@pytest.mark.parametrize("detached", [False, True], ids=["same-group", "setsid"])
def test_grandchildren_get_a_sigterm_before_the_sigkill(tmp_path, detached):
    """The grace is the worker's: a grandchild gets its SIGTERM, and time only while the
    worker itself is still stopping (here 0.5 s)."""
    marker = tmp_path / "term-marker"
    w = _started(_spec(tmp_path, "linger"))
    try:
        args = {"url": "fake://term-child", "marker": str(marker), "detached": detached}
        child = int(_run(w.call("engine_fetch", args))["html"])
        assert _alive(child) and (os.getpgid(child) == child) is detached
    finally:
        w.stop()
    assert _wait_for(lambda: not _alive(child), 10)
    assert marker.read_bytes() == b"term"


def test_a_same_group_orphan_gets_a_sigterm_too(tmp_path):
    """Its parent exited, so no tree walk finds it: only the group signal does."""
    marker = tmp_path / "orphan-marker"
    w = _started(_spec(tmp_path, "linger"))
    try:
        reply = _run(w.call("engine_fetch", {"url": "fake://term-orphan", "marker": str(marker)}))
        orphan = int(reply["html"])
        assert _alive(orphan) and os.getpgid(orphan) == w.status()["pid"]
        assert orphan not in supervisor.descendants(w.status()["pid"])
    finally:
        w.stop()
    assert _wait_for(lambda: not _alive(orphan), 10)
    assert marker.read_bytes() == b"term"


def test_the_engines_children_never_inherit_the_protocol(tmp_path):
    w = _started(_spec(tmp_path))
    try:
        fds = _run(w.call("engine_fetch", {"url": "fake://child-fds"}))["html"]
    finally:
        w.stop()
    assert json.loads(fds.replace("'", '"')) == ["0", "1", "2", "3"]  # 3: its own listdir


ORPHANED_DETACHED = """
import ctypes, json, os, subprocess, sys, time
sys.path.insert(0, {src!r})
from frankenweb.launcher import Launcher
from frankenweb.paths import resolve
ctypes.CDLL("libc.so.6").prctl(36, 1, 0, 0, 0)  # what the launcher does
core = subprocess.run(
    [sys.executable, "-c", {core!r}], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True
)
child = int(core.stdout.split()[-1])
with open(f"/proc/{{child}}/stat") as f:
    adopted = int(f.read().rsplit(")", 1)[1].split()[1]) == os.getpid()
killed = Launcher(resolve(), "127.0.0.1", 0, subreaper=True).reap_orphans()
print(json.dumps({{"adopted": adopted, "killed": killed == [child]}}), flush=True)
"""

CRASHING_CORE = """
import asyncio, dataclasses, os, sys, time
from pathlib import Path
sys.path[:0] = [{src!r}, {fake!r}]
os.environ["FAKE_MODE"] = ""
from frankenweb.workers.client import Worker, WorkerGone, WorkerSpec
spec = WorkerSpec(name="fake", python=Path(sys.executable), module="fw_fake_worker",
    code_path=({src!r}, {fake!r}), state_dir=Path({state!r}), env_allow=("PATH", "FAKE_MODE"),
    backoff_s=(0.05,), health_every_s=0.3)
w = Worker(spec)
w.start()
while w.state != "up":
    time.sleep(0.05)
child = asyncio.run(w.call("engine_fetch", {{"url": "fake://setsid"}}))["html"]
try:
    asyncio.run(w.call("engine_fetch", {{"url": "fake://crash"}}))
except WorkerGone:
    pass
w.stop()
print(child)
"""


def test_a_detached_orphan_of_a_crashed_worker_is_reaped(paths, tmp_path, monkeypatch):
    """A worker that exits on its own cannot take a setsid child with it: the child is
    orphaned to the nearest subreaper, the launcher, whose reaper kills it."""
    src = str(Path(__file__).parent.parent / "src")
    for k in ("store", "run", "data", "cache"):
        monkeypatch.setenv(f"FW_{k.upper()}", str(getattr(paths, k)))
    core = CRASHING_CORE.format(src=src, fake=FAKE_DIR, state=str(tmp_path / "w"))
    out = subprocess.run(
        [sys.executable, "-c", ORPHANED_DETACHED.format(src=src, core=core)],
        capture_output=True,
        timeout=60,
        check=True,
    ).stdout
    assert json.loads(out) == {"adopted": True, "killed": True}


# --- review fixes: an outer cancel reaches the worker (N4) -------------------------------------


def test_a_cancelled_caller_cancels_the_call_in_the_worker(tmp_path):
    w = _started(_spec(tmp_path))
    try:

        async def go() -> dict:
            t = asyncio.create_task(w.call("engine_fetch", {"url": "fake://slow"}, 20.0))
            await asyncio.sleep(0.5)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
            return await w.call("engine_info", {})

        _run(go())
        assert _wait_for(lambda: _run(w.call("engine_info", {}))["cancelled"] == 1, 5)
        assert w._rpc is not None and not w._rpc._pending
    finally:
        w.stop()


# --- review fixes: smaller gaps (N6) -----------------------------------------------------------


def test_a_wheel_without_a_digest_is_refused(tmp_path):
    wheel = tmp_path / "core.whl"
    wheel.write_bytes(b"a wheel")
    w = _started(_spec(tmp_path, max_starts=1, code_path=(str(wheel), SRC, FAKE_DIR)))
    try:
        assert w.state == "down" and "no recorded sha256" in w.managed.last_error
    finally:
        w.stop()


def test_no_call_while_the_worker_is_not_up_even_with_a_live_channel(tmp_path):
    w = _started(_spec(tmp_path, health_every_s=60.0))
    try:
        assert w._rpc is not None and w._rpc.initialized
        w.managed.state = "starting"
        with pytest.raises(WorkerDown, match="is starting"):
            _run(w.call("engine_info", {}))
    finally:
        w.stop()


def test_escaped_fetch_frame_stops_before_paid_fallback(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from frankenweb import chains
    from frankenweb.engines.fakes import FakeFetcher

    async def go() -> None:
        engine = WorkerEngine(EngineContext("fake", "1"), _spec(tmp_path))
        await engine.start()
        try:
            assert await asyncio.to_thread(_wait_for, lambda: engine.worker.state == "up")
            paid = FakeFetcher("paid")
            guard = AsyncMock(spec=chains.Guard)
            guard.allow.return_value = chains.Decision(True, "test")
            guard.spent.return_value = None
            runner = chains.Runner(
                chains.http_only(["fake", "paid"]),
                {"fake": chains.Slot(engine, "free"), "paid": chains.Slot(paid, "paid")},
                None,
                guard,
            )
            result = await runner.run("https://example.test/escaped")
            assert result.tiers_tried == ["http: error (response size limit)"]
            guard.allow.assert_not_awaited()
            guard.spent.assert_not_awaited()
            assert paid.calls == []
            # An ordinary worker failure still reaches the guarded alternative.
            await runner.run("fake://engine-error")
            guard.allow.assert_awaited_once()
            guard.spent.assert_awaited_once()
            assert paid.calls == ["fake://engine-error"]
            assert (await engine.health()).ok
        finally:
            await engine.stop()

    _run(go())


def test_the_host_never_sends_a_frame_over_the_limit(monkeypatch):
    from frankenweb.workers import host

    monkeypatch.setattr(host, "MAX_FRAME", 200)
    r, wfd = os.pipe()
    try:
        host.Host(object(), wfd).send({"jsonrpc": "2.0", "id": 7, "result": {"x": "a" * 500}})
        msg = json.loads(os.read(r, 1000))
    finally:
        os.close(r)
        os.close(wfd)
    assert msg == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": host.FRAME_TOO_LARGE, "message": "answer larger than the frame limit"},
    }


# --- review fixes: no .env reaches the worker (F2) ---------------------------------------------


def test_the_worker_state_dir_is_fresh_each_start(tmp_path):
    w = _started(_spec(tmp_path, health_every_s=60.0))
    try:
        info = _run(w.call("engine_info", {}))
        assert info["env"]["PYTHON_DOTENV_DISABLED"] == "1"
        assert info["env"]["HOME"] == str(tmp_path / "w" / "home")
        stop = tmp_path / "w" / "cwd" / ".env"
        assert info["cwd"] == str(stop.parent)
        assert stop.read_bytes() == b"" and stop.stat().st_mode & 0o777 == 0o400
        (tmp_path / "w" / "home" / "left-over").write_text("x")
        first = w.status()["pid"]
        os.kill(first, 9)
        assert _wait_for(lambda: w.state == "up" and w.status()["pid"] not in (None, first))
        assert not (tmp_path / "w" / "home" / "left-over").exists()
    finally:
        w.stop()


def test_a_dotenv_above_the_worker_is_never_read(tmp_path):
    """crawl4ai calls a bare load_dotenv() at import; under -c it walks up from the cwd.
    Each assertion fails when its own fix is gone: the env switch, the stopper file."""
    state = tmp_path / "a" / "b" / "w"
    for d in (tmp_path, tmp_path / "a", tmp_path / "a" / "b"):
        d.mkdir(exist_ok=True)
        (d / ".env").write_text("FW_DOTENV_CANARY=1\nYDC_API_KEY=ydc_canary\n")
    w = _started(_spec(tmp_path, "dotenv", state_dir=state))
    try:
        assert w.state == "up", w.status()
        info = _run(w.call("engine_info", {}))
    finally:
        w.stop()
    assert info["env"]["PYTHON_DOTENV_DISABLED"] == "1"  # dotenv loads nothing
    assert info["dotenv_found"] == str(state / "cwd" / ".env")  # the walk ends at the stopper
    assert "FW_DOTENV_CANARY" not in info["env"] and "YDC_API_KEY" not in info["env"]


def test_the_supervisor_loads_fork_hooks_before_it_forks():
    """A module that registers fork hooks during another thread's fork breaks a lock."""
    code = "import sys, frankenweb.supervisor; print('concurrent.futures.thread' in sys.modules)"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=30
    )
    assert out.stdout.strip() == "True"


# --- the drop: no engine code runs privileged ----------------------------------------------


def test_a_worker_runs_with_no_new_privs_and_its_parent_death_signal(tmp_path, monkeypatch):
    # A uid change clears the signal. Start without it here too, so a same-uid
    # host cannot pass just by inheriting the supervisor's setting.
    monkeypatch.setattr(supervisor, "_pdeathsig", lambda: None)
    w = _started(_spec(tmp_path))
    try:
        info = _run(w.call("engine_info", {}))
    finally:
        w.stop()
    assert info["status"]["NoNewPrivs"] == "1"
    assert int(info["status"]["CapInh"], 16) == 0 and int(info["status"]["CapEff"], 16) == 0
    assert info["pdeathsig"] == 9  # set again by the host after setpriv


def test_drop_argv_on_host_without_image_accounts(monkeypatch):
    def missing(name: str) -> pwd.struct_passwd:
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", missing)
    monkeypatch.setattr(client.os, "geteuid", lambda: 0)
    with pytest.raises(OSError, match="no worker user 'fwworker'"):
        client.drop_argv()
    monkeypatch.setattr(client.os, "geteuid", lambda: 1000)
    assert client.drop_argv() == (client.SAME_UID_DROP, None)
    monkeypatch.delenv("FW_UNSAFE_SAME_UID_OP")
    with pytest.raises(OSError, match="FW_UNSAFE_SAME_UID_OP=1"):
        client.drop_argv()


@pytest.mark.parametrize("opt_in", [None, "", "0", "true", "01", "1 "])
def test_a_non_root_core_needs_the_owners_opt_in(tmp_path, monkeypatch, opt_in, capsys):
    if opt_in is None:
        monkeypatch.delenv("FW_UNSAFE_SAME_UID_OP")
    else:
        monkeypatch.setenv("FW_UNSAFE_SAME_UID_OP", opt_in)
    w = _started(_spec(tmp_path, max_starts=1))
    try:
        assert w.state == "down" and "FW_UNSAFE_SAME_UID_OP" in w.managed.last_error
        assert w.status()["privilege_mode"] is None
        assert "WARNING" not in capsys.readouterr().err
    finally:
        w.stop()


def test_same_uid_warning_and_status_on_every_launch(tmp_path, capsys):
    w = _started(_spec(tmp_path))
    try:
        first = w.status()["pid"]
        assert w.status()["privilege_mode"] == "same-uid"
        os.kill(first, 9)
        assert _wait_for(lambda: w.state == "up" and w.status()["pid"] not in (None, first))
        assert w.status()["privilege_mode"] == "same-uid"
    finally:
        w.stop()
    assert w.status()["privilege_mode"] is None
    warning = capsys.readouterr().err
    assert warning.count("WARNING: worker fake running with FW_UNSAFE_SAME_UID_OP=1") == 2
    assert warning.count("sharing op's uid may read the token during an op call") == 2


@pytest.fixture
def root_drop(monkeypatch):
    def lookup(name: str) -> pwd.struct_passwd:
        uid, gid = {"fw": (981, 982), "fwop": (983, 984), "fwworker": (990, 991)}[name]
        return pwd.struct_passwd((name, "x", uid, gid, "", f"/home/{name}", "/bin/false"))

    monkeypatch.setattr(client.os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lookup)
    # pytest's directories under /tmp are not root-owned or traversable.
    monkeypatch.setattr(client, "_check_parent", lambda fd: None)
    return [
        "setpriv",
        "--reuid=990",
        "--regid=991",
        "--clear-groups",
        "--inh-caps=-all",
        "--bounding-set=-all",
        "--no-new-privs",
        "--",
    ]


def test_root_worker_rejects_op_before_handing_over_state(tmp_path, monkeypatch, root_drop):
    monkeypatch.setenv("FW_OP_USER", "fwworker")
    w = _started(_spec(tmp_path, max_starts=1))
    try:
        assert w.state == "down" and "op user" in w.down_reason()
        assert not w.spec.state_dir.exists()
    finally:
        w.stop()


@pytest.mark.parametrize(
    ("uid", "gid", "reason"),
    [(0, 991, "root"), (990, 0, "root"), (981, 991, "browser"), (990, 982, "browser")],
)
def test_root_worker_refuses_shared_ids(monkeypatch, root_drop, uid, gid, reason):
    original = pwd.getpwnam
    worker = pwd.struct_passwd(("fwworker", "x", uid, gid, "", "/w", "/bin/false"))
    monkeypatch.setattr(
        pwd, "getpwnam", lambda name: worker if name == "fwworker" else original(name)
    )
    with pytest.raises(OSError, match=reason):
        client.drop_argv()


@pytest.mark.parametrize("wrong", ["uid", "gid", "groups", None])
def test_dropped_host_requires_worker_identity(monkeypatch, root_drop, capsys, wrong):
    from frankenweb import secrets
    from frankenweb.workers import host

    monkeypatch.setattr(secrets, "privilege_problem", lambda: None)
    monkeypatch.setattr(os, "getresuid", lambda: (990, 990, 981 if wrong == "uid" else 990))
    monkeypatch.setattr(os, "getresgid", lambda: (991, 991, 982 if wrong == "gid" else 991))
    monkeypatch.setattr(os, "getgroups", lambda: [984] if wrong == "groups" else [])
    if wrong is None:
        host.check_privileges("fake", "dropped")
        return
    with pytest.raises(SystemExit) as exc:
        host.check_privileges("fake", "dropped")
    assert exc.value.code == 126
    assert "refusing to run engine code: expected fwworker" in capsys.readouterr().err


def test_a_root_core_drops_the_worker_and_hands_it_its_dirs(
    tmp_path, monkeypatch, root_drop, capsys
):
    owned = []

    def record(fd: int, uid: int, gid: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        assert (uid, gid) == (990, 991)
        assert not any(parent in owned for parent in path.parents)
        owned.append(path)

    monkeypatch.setattr(client.os, "fchown", record)
    w = tmp_path / "workers" / "w"
    argv = Worker(_spec(tmp_path, state_dir=w))._argv()
    drop = root_drop
    assert argv[: len(drop)] == drop and argv[-1] == "dropped"
    assert "FW_UNSAFE_SAME_UID_OP" not in capsys.readouterr().err
    assert w.parent.stat().st_mode & 0o777 == 0o711
    assert owned == [w / "cwd" / ".env", w / "home", w / "cwd", w]


def test_untrusted_worker_parent_is_refused(tmp_path):
    with client._directory(str(tmp_path)) as fd, pytest.raises(OSError, match="root-owned"):
        client._check_parent(fd)


@pytest.mark.parametrize("link", ["ancestor", "parent", "state"])
def test_root_setup_refuses_links(tmp_path, root_drop, link):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = tmp_path / "ancestor" / "parent" / "state"
    path = next(p for p in (target, *target.parents) if p.name == link)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(outside)
    with pytest.raises(OSError):
        Worker(_spec(tmp_path, state_dir=target))._argv()
    assert not list(outside.iterdir())


def test_cleanup_failure_prevents_handoff(tmp_path, root_drop, monkeypatch):
    def fail(*args, **kwargs):
        raise PermissionError("cleanup failed")

    monkeypatch.setattr(client.shutil, "rmtree", fail)
    monkeypatch.setattr(client.os, "fchown", lambda *_: pytest.fail("unexpected handoff"))
    with pytest.raises(PermissionError, match="cleanup failed"):
        Worker(_spec(tmp_path))._argv()
    assert not (tmp_path / "w").exists()


HOST_CHECK = (
    "import sys; from frankenweb.workers import host; host.check_privileges('m', sys.argv[1])"
)


@pytest.mark.parametrize(
    ("prefix", "mode", "code"),
    [
        ((), "dropped", 126),  # this test process keeps CAP_SETUID in its bounding set
        ((), "same-uid", 126),  # no no_new_privs
        (tuple(client.SAME_UID_DROP), "same-uid", 0),
        (tuple(client.SAME_UID_DROP), "dropped", 126),  # still has bounding capabilities
        (tuple(client.SAME_UID_DROP), "bogus", 126),
    ],
)
def test_the_host_checks_its_privileges_before_engine_code(prefix, mode, code):
    if os.geteuid() == 0:
        pytest.skip("runs as root")
    out = subprocess.run(
        [*prefix, sys.executable, "-I", "-c", HOST_CHECK, mode],
        env={"PATH": os.environ["PATH"]},  # -I: frankenweb comes from the venv
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == code, out.stderr
    if code:
        assert "refusing to run engine code" in out.stderr or "unknown privilege" in out.stderr


def test_a_worker_started_without_the_drop_refuses_to_run(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(client, "SAME_UID_DROP", [])  # no setpriv: no no_new_privs
    w = _started(_spec(tmp_path, max_starts=1))
    try:
        assert w.state == "down" and "exited with 126" in w.managed.last_error
        assert "worker fw_fake_worker: refusing to run engine code" in capfd.readouterr().err
    finally:
        w.stop()
