"""Launcher integration with a real loopback staging child and no network engines."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from frankenweb import cli, control, stats, store
from frankenweb.admin.api import AdminAPI
from frankenweb.corpus import Corpus, load, runner, stage
from frankenweb.launcher import Launcher
from frankenweb.mcp.access import FD, verifier
from frankenweb.paths import Paths
from frankenweb.settings.server import AdminClient


def endpoint(fetch: runner.Fetch, corpus: Corpus | None = None) -> runner.Endpoint:
    def reply(body: dict) -> tuple[int, dict]:
        code, out = fetch(body)
        session = corpus.cases[body["id"]].get("session", "none") if corpus else "none"
        free = "cost" not in out["failed"]
        return code, runner.Challenge(bytes(32), body).seal(out, session if free else None, free)

    return runner.Endpoint(reply, bytes(32))


LIVE = "1" * 16
CANDIDATE = "2" * 16
POLICY = """
schema = 1
[run]
free_steps_only = true
max_live_runs_per_day = 2
stop_on = ["amazon-soft-block", "aliexpress-slider"]
pace_s = { default = 0.01 }

[[case]]
id = "empty"
kind = "http-error"
url = "https://synthetic.invalid/"
[case.expect]
status = ["error"]
cost = "free"
"""
NO_ENGINES = """
schema = 1
[steps]
http = []
browser = []
stealth = []
vpn = []
docs = []
paid = []
[chain.default]
steps = ["http"]
min_chars = 0
[chain.documents]
steps = ["docs"]
min_chars = 0
"""


@pytest.fixture
def launcher(paths: Paths, monkeypatch: pytest.MonkeyPatch, make_gen: Callable) -> Launcher:
    paths.run.mkdir()
    (paths.defaults / "corpus").mkdir()
    (paths.defaults / "corpus/corpus.toml").write_text(POLICY)
    (paths.defaults / "chains.toml").write_text(NO_ENGINES)
    make_gen(LIVE)
    store.set_current(paths, LIVE)
    make_gen(
        CANDIDATE,
        {
            "genid": CANDIDATE,
            "groups": {"core": {"venv": sys.prefix}},
            "engines": {
                "http": {"entry": "unreachable:Paid", "cost": "paid", "run_mode": "inproc"}
            },
        },
    )
    app = Launcher(paths, "127.0.0.1", 0)
    monkeypatch.setattr(runner, "ready", lambda p, g: p == paths and g == LIVE)
    monkeypatch.setattr(app.corpus, "sync", lambda *_: CANDIDATE)
    monkeypatch.setattr(
        store, "verify", lambda p, g: [] if g == CANDIDATE else ["wrong generation"]
    )
    app.corpus._instance = bytes(32)
    return app


@pytest.mark.parametrize(
    "fault",
    [
        "nonce",
        "id",
        "generation",
        "digest",
        "profile",
        "instance",
        "cost",
        "status",
        "failed",
        "wall_s",
        "stop",
        "missing",
        "expired",
    ],
)
def test_reject_substitution(monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    instance = bytes(32)
    if fault == "expired":
        clock = iter([0, runner.TIMEOUT + 1])
        monkeypatch.setattr(runner, "time", type("Clock", (), {"monotonic": lambda: next(clock)}))

    def fetch(body: dict) -> tuple[int, dict]:
        summary = {
            "generation": body["generation"],
            "id": body["id"],
            "status": "ok",
            "wall_s": 1,
            "failed": [],
            "stop": None,
        }
        if fault in body:
            body[fault] = "different"
        key = b"x" * 32 if fault == "instance" else instance
        session = "none" if fault == "profile" else "aliexpress"
        reply = runner.Challenge(key, body).seal(summary, session, fault != "cost")
        if fault == "missing":
            reply.pop("proof")
        if fault in ("status", "failed", "wall_s", "stop"):
            reply[fault] = {
                "status": "partial",
                "failed": ["blocks"],
                "wall_s": 2,
                "stop": "aliexpress-slider",
            }[fault]
        return 200, reply

    with pytest.raises(ValueError, match="invalid corpus reply"):
        runner.checked(runner.Endpoint(fetch, instance), LIVE, "digest", "item", "aliexpress")


def test_health_uses_internal_socket(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(sock: Path, method: str, path: str, timeout: float) -> tuple[int, dict]:
        assert (sock, method, path, timeout) == (paths.core_sock, "GET", "/health", 5)
        return 200, {"ok": True, "generation": LIVE}

    monkeypatch.setattr(control, "core_request", fake)
    assert runner.ready(paths, LIVE)
    assert not runner.ready(paths, CANDIDATE)


@pytest.mark.parametrize("fail", [False, True])
def test_real_stage(launcher: Launcher, monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    paths = launcher.paths
    paths.core_sock.write_text("live socket marker")
    seen = []

    def live(body: dict) -> tuple[int, dict]:
        proc = launcher.corpus.child
        assert proc and proc.poll() is None
        assert body["generation"] == LIVE
        seen.append(proc)
        if fail:
            raise OSError("sensitive exception text")
        return 200, {
            "generation": LIVE,
            "id": "empty",
            "status": "error",
            "wall_s": 1,
            "failed": [],
            "stop": None,
        }

    monkeypatch.setattr(launcher.corpus, "live", endpoint(live).fetch)
    report = launcher.corpus.run()
    assert len(seen) == 1, report
    assert seen[0].poll() is not None and launcher.corpus.child is None
    assert report["ok"] is not fail and report["candidate"] == CANDIDATE
    if fail:
        assert report["error"] == "comparison" and "sensitive" not in str(report)
    assert (
        store.read_pointer(paths, "current") == LIVE
        and store.read_pointer(paths, "previous") is None
    )
    assert list(paths.run.iterdir()) == [paths.core_sock]
    assert paths.core_sock.read_text() == "live socket marker" and not paths.cache.exists()
    (row,) = stats.recent(paths.stats_db)
    assert row["generation"] == CANDIDATE and row["domain"] == "synthetic.invalid"


def test_reaper_and_cancel(launcher: Launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    from frankenweb import opreap

    paths = launcher.paths
    with (
        pytest.raises(RuntimeError, match="candidate exited"),
        launcher.corpus.candidate(paths, CANDIDATE),
    ):
        proc = launcher.corpus.child
        assert proc
        monkeypatch.setattr(opreap, "children", lambda _: [proc.pid])
        assert not launcher.reap_orphans() and proc.poll() is None
        with socket.socket() as sock:
            launcher._dispatch({"cmd": "lock"}, sock, b"")
        assert proc.poll() is not None and launcher.corpus.cancel.is_set()


def test_candidate_auth_is_separate(launcher: Launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = launcher.paths
    launcher._token = bytearray(b"synthetic-service")
    monkeypatch.setenv("FW_MCP_BEARER", "synthetic-client")
    launcher.access.digest = verifier(b"synthetic-client")
    env = launcher.corpus.env(paths)
    assert not {"FW_TOKEN_FD", "FW_MCP_BEARER", "FW_MCP_BEARER_FD"}.intersection(env)
    assert not any("synthetic-" in value for value in env.values())
    original = runner.staged

    keys: list[str] = []

    def check_keys(port: int, key: str, body: dict) -> tuple[int, dict]:
        for wrong in ("synthetic-service", "synthetic-client", *keys):
            assert original(port, wrong, body) == (403, {})
        if key in keys:
            pytest.fail("candidate key reused")
        keys.append(key)
        return original(port, key, body)

    monkeypatch.setattr(runner, "staged", check_keys)
    spawn = runner.supervisor.spawn
    channels = []

    def checked_spawn(argv: list[str], env: dict[str, str], **kwargs: Any) -> subprocess.Popen:
        fds = kwargs["pass_fds"]
        assert len(fds) == 2 and tuple(map(int, argv[-2:])) == fds
        assert FD not in env and "FW_TOKEN_FD" not in env
        assert launcher.access.sender is not None
        assert launcher.access.sender.fileno() not in fds and launcher.access.fd not in fds
        channels.append(fds)
        return spawn(argv, env, **kwargs)

    monkeypatch.setattr(runner.supervisor, "spawn", checked_spawn)
    try:
        with socket.socket(fileno=launcher.access.open()) as live:
            monkeypatch.setenv(FD, str(live.fileno()))
            assert launcher._live_env()[FD] == str(live.fileno())
            for _ in range(2):
                with launcher.corpus.candidate(paths, CANDIDATE) as fetch:
                    result = runner.checked(fetch, CANDIDATE, load(paths.defaults).digest, "empty")
                assert result["failed"] == [] and "synthetic-" not in json.dumps(result)
    finally:
        launcher.access.close()
    assert len(channels) == 2
    assert len(stats.recent(paths.stats_db)) == 7


def test_unclean_shutdown_invalidates_comparison(
    launcher: Launcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    def force_exit(proc: subprocess.Popen) -> None:
        proc.kill()
        proc.wait(timeout=5)

    def live(body: dict) -> tuple[int, dict]:
        return 200, {
            "id": body["id"],
            "generation": LIVE,
            "status": "error",
            "wall_s": 1,
            "failed": [],
            "stop": None,
        }

    monkeypatch.setattr(runner.supervisor, "kill_group", force_exit)
    monkeypatch.setattr(launcher.corpus, "live", endpoint(live).fetch)
    report = launcher.corpus.run()
    assert report["cases"][0]["regressions"] == []
    assert not report["ok"] and not report["complete"] and not report["parity_ok"]
    assert launcher.corpus.child is None


def test_candidate_drains_queued_statistics(launcher: Launcher) -> None:
    paths = launcher.paths
    # Hold the writer beyond the HTTP shutdown grace tick.
    stats.connect(paths.stats_db).close()
    db = sqlite3.connect(paths.stats_db, check_same_thread=False)
    try:
        with launcher.corpus.candidate(paths, CANDIDATE) as fetch:
            db.execute("BEGIN IMMEDIATE")
            runner.checked(fetch, CANDIDATE, load(paths.defaults).digest, "empty")
            timer = threading.Timer(0.7, db.rollback)
            timer.start()
        timer.join()
        assert db.execute("SELECT COUNT(*) FROM calls").fetchone() == (1,)
    finally:
        db.close()


def test_verify_failure_and_cap(launcher: Launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "verify", lambda *a: ["tampered"])
    with launcher.corpus.busy:
        assert launcher.corpus.run()["error"] == "busy"
    assert launcher.corpus.run()["error"] == "startup"
    monkeypatch.setattr(store, "verify", lambda *a: [])
    (launcher.paths.defaults / "chains.toml").write_text("bad")
    assert launcher.corpus.run()["error"] == "startup"
    assert launcher.corpus.child is None and not list(launcher.paths.run.iterdir())
    restarted = Launcher(launcher.paths, "127.0.0.1", 0)
    restarted.corpus._instance = bytes(32)
    assert restarted.corpus.run()["error"] == "daily-limit"


def test_atomic_cap(paths: Paths) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(lambda _: runner.reserve(paths, 2), range(16))) == 2


@pytest.mark.parametrize(
    "before,after",
    [
        ("= true", "= false"),
        ("= 2", "= 3"),
        ("= 2", "= true"),
        ("amazon-soft-block", "other"),
        ("0.01", "nan"),
        ("0.01", "0"),
        ("cost", "unknown"),
    ],
)
def test_bad_policy(launcher: Launcher, before: str, after: str) -> None:
    path = launcher.paths.defaults / "corpus/corpus.toml"
    path.write_text(POLICY.replace(before, after))
    assert launcher.corpus.run()["error"] == "policy"


def test_sync_never_activates(monkeypatch: pytest.MonkeyPatch, paths: Paths) -> None:
    calls = []

    def sync(paths: Paths, activate: str, stage_live: str) -> store.SyncResult:
        calls.append((activate, stage_live))
        return store.SyncResult(CANDIDATE, True, False, [])

    monkeypatch.setattr(store, "sync", sync)
    monkeypatch.setattr(stage.hardening, "no_dumps", lambda: None)
    monkeypatch.setattr(sys, "argv", ["stage", "sync", LIVE])
    stage.main()
    assert calls == [("no", LIVE)]


@pytest.mark.parametrize("stop_at", [0, 1, 2])
def test_pace_and_stop(stop_at: int, monkeypatch: pytest.MonkeyPatch) -> None:
    corpus = load(Path.cwd())
    keys = ("aliexpress-item-a", "aliexpress-item-a-logged-out", "amazon-frame-only")
    subset = Corpus(corpus.digest, {k: corpus.cases[k] for k in keys}, 2, corpus.pace)
    report: dict = {"ok": False, "live": LIVE, "candidate": CANDIDATE, "cases": []}
    waits = []
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda n: waits.append(round(n, 1)))

    def fetch(body: dict) -> tuple[int, dict]:
        new = body["generation"] == CANDIDATE
        return 200, {
            "generation": body["generation"],
            "id": body["id"],
            "status": "ok",
            "wall_s": 1,
            "failed": ["blocks"] if new else [],
            "stop": "aliexpress-slider" if len(waits) == stop_at else None,
        }

    runner.compare(subset, report, endpoint(fetch, subset), endpoint(fetch, subset), stop)
    assert report["ok"] is False
    if stop_at:
        assert report["error"] == "aliexpress-slider" and len(waits) == stop_at
    else:
        assert waits == [0, 20, 20, 20, 0, 3]
        assert all(r["regressions"] == ["blocks"] for r in report["cases"])


def test_admin_and_host(launcher: Launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = launcher.paths
    calls = []

    def run() -> dict:
        calls.append(1)
        return {"ok": len(calls) == 1, "cases": []}

    monkeypatch.setattr(launcher.corpus, "run", run)
    admin = AdminAPI(launcher, paths.run / "admin.sock", corpus=run)
    admin.start()
    url = "/v0/corpus/run"
    try:
        assert control.core_request(admin.path, "GET", url)[0] == 405
        assert control.core_request(admin.path, "POST", url, {"free": False})[0] == 400
        assert not calls
        assert AdminClient(admin.path, timeout=0).call("POST", url) == (
            200,
            {"ok": True, "cases": []},
        )
    finally:
        admin.stop()
    monkeypatch.setattr(cli, "resolve", lambda: paths)
    dest = paths.data / "report.json"
    paths.data.mkdir()
    args = ["corpus", "run", "--report", str(dest), "--commit"]
    assert cli.main([*args, "bad"]) == 2 and not dest.exists()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        srv.bind(str(paths.control_sock))
        srv.listen()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lambda: launcher.handle(srv.accept()[0]))
            assert cli.main([*args, "a" * 40]) == 1
            future.result()
    report = json.loads(dest.read_text())
    assert len(calls) == 2 and report["commit_status"]["state"] == "failure"
    assert report["commit"] == "a" * 40 and os.stat(dest).st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "changes",
    [
        {"generation": LIVE},
        {"status": "unknown"},
        {"failed": ["private"]},
        {"stop": "private"},
        {"wall_s": float("nan")},
        {"extra": "private"},
    ],
)
def test_malformed_summary(changes: dict) -> None:
    def fetch(body: dict) -> tuple[int, dict]:
        return 200, {
            "generation": CANDIDATE,
            "id": "empty",
            "status": "ok",
            "wall_s": 1,
            "failed": [],
            "stop": None,
            "proof": "invalid",
            **changes,
        }

    with pytest.raises(ValueError, match="invalid corpus reply"):
        runner.checked(runner.Endpoint(fetch, bytes(32)), CANDIDATE, "digest", "empty")


@pytest.mark.parametrize(
    ("shared", "extra", "ok", "complete"),
    [
        (["blocks"], [], True, True),
        (["max_wall_s"], [], False, True),
        (["must_contain[0]"], ["must_contain[1]"], False, True),
        (["cost"], [], False, False),
    ],
)
def test_update_and_parity(
    launcher: Launcher, shared: list[str], extra: list[str], ok: bool, complete: bool
) -> None:
    corpus = load(launcher.paths.defaults)
    report: dict = {"live": LIVE, "candidate": CANDIDATE, "cases": []}
    seen = []

    def fetch(body: dict) -> tuple[int, dict]:
        seen.append(body["generation"])
        failed = shared + (extra if body["generation"] == CANDIDATE else [])
        return 200, {
            "generation": body["generation"],
            "id": "empty",
            "status": "error",
            "wall_s": 1,
            "failed": failed,
            "stop": None,
        }

    runner.compare(corpus, report, endpoint(fetch), endpoint(fetch), threading.Event())
    assert report["ok"] is ok and report["complete"] is complete and not report["parity_ok"]
    assert seen == ([CANDIDATE, LIVE] if complete else [CANDIDATE])
    assert report["cases"][0]["candidate"]["failed"] == shared + extra


def test_status_and_time_regressions(launcher: Launcher) -> None:
    corpus = load(launcher.paths.defaults)
    corpus.cases["empty"]["expect"].update(status=["ok", "partial"], max_wall_s=2)
    report: dict = {"ok": False, "live": LIVE, "candidate": CANDIDATE, "cases": []}

    def fetch(body: dict) -> tuple[int, dict]:
        new = body["generation"] == CANDIDATE
        return 200, {
            "generation": body["generation"],
            "id": "empty",
            "status": "partial" if new else "ok",
            "wall_s": 3 if new else 1,
            "failed": [],
            "stop": None,
        }

    runner.compare(corpus, report, endpoint(fetch), endpoint(fetch), threading.Event())
    assert report["ok"] is False and report["cases"][0]["regressions"] == ["max_wall_s", "status"]
