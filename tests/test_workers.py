"""Worker mode with a fake worker: no network, no engine venv (the core's Python runs it)."""

import asyncio
import dataclasses
import json
import os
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
    except FileNotFoundError:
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


def test_library_prints_do_not_reach_the_protocol(tmp_path):
    """crawl4ai prints to stdout: the host moves fd 1 to stderr before the import."""
    w = _started(_spec(tmp_path, "print"))
    try:
        assert w.state == "up", w.managed.last_error
        reply = _run(w.call("engine_fetch", {"url": "https://a.test/"}))
        assert reply["status"] == "ok"
        info = _run(w.call("engine_info", {}))
        assert info["fds"]["1"] == info["fds"]["2"]
    finally:
        w.stop()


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
    hi_r, hi_w = os.dup2(r, 60), os.dup2(wfd, 61)
    os.set_inheritable(hi_r, True)
    os.set_inheritable(hi_w, True)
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
    }
    assert env["SEARXNG_URL"] == "http://searx.test:8080"
    assert env["HOME"] == str(tmp_path / "w" / "home")  # ours, not the allowlisted one
    assert env["PLAYWRIGHT_AUTO_INSTALL"] == "false"
    assert "60" not in info["fds"] and "61" not in info["fds"]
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
    env = supervisor.engine_env(
        ("OP_CONNECT_HOST", "FW_STORE", "SOME_SESSION_ID", "Lower_Token", "LANG"),
        {"HOME": "/h"},
    )
    assert env == {"LANG": "C.UTF-8", "HOME": "/h"}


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


def _talker(line: bytes) -> subprocess.Popen:
    code = f"import sys,time; sys.stdin.readline(); sys.stdout.buffer.write({line!r}); "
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
    _rid, fut = rpc.request("ping", {})
    with pytest.raises(WorkerGone, match=why):
        fut.result(timeout=10)
    assert proc.wait(timeout=10) is not None
    with pytest.raises(WorkerGone):
        rpc.request("ping", {})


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
        _a, fa = rpc.request("x", {"n": 1})
        _b, fb = rpc.request("x", {"n": 2})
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
        tmp_path / "s", tmp_path / "d", doc, "searxncrawl", "m", ("PATH", "SEARXNG_URL")
    )
    assert spec.python == Path("/s/engines/group-searxncrawl/k/bin/python")
    assert spec.code_path == (
        str(tmp_path / "s/cas/sha256/ab" / ("ab" * 32) / "frankenweb-0.1.0-py3-none-any.whl"),
    )
    assert spec.wheel_sha256 == "ab" * 32
    assert spec.state_dir == tmp_path / "d" / "workers" / "searxncrawl"
    assert WorkerSpec.from_dict(spec.as_dict()) == spec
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
