"""The launcher's internal admin API (S3.1)."""

import http.client
import json
import threading
import time
from typing import Any

import pytest

from frankenweb import launcher as launcher_mod
from frankenweb import stats, store
from frankenweb.admin import api as api_mod
from frankenweb.admin import statsview
from frankenweb.launcher import Launcher


def ask(port: int, method: str, path: str, host: str | None = None, body: bytes = b""):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body or None, headers={"Host": host or f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else None)
    finally:
        conn.close()


class View:
    def __init__(self, paths, fail: bool = False):
        self.paths = paths
        self.fail = fail

    def status(self) -> dict:
        if self.fail:
            raise RuntimeError("boom /secret/path")
        return {"generation": "g1", "live_verify": {"ok": True, "problems": []}}


@pytest.fixture
def api(paths):
    a = api_mod.AdminAPI(View(paths), "127.0.0.1", 0, allow_hosts=("web:9556",))
    a.start()
    yield a
    a.stop()


def test_main_binds_the_admin_api_to_loopback_by_default(monkeypatch):
    seen = {}

    class Fake:
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)

        def run(self):
            pass

    monkeypatch.setattr(launcher_mod, "Launcher", Fake)
    monkeypatch.setattr(launcher_mod.hardening, "no_dumps", lambda: None)
    launcher_mod.main([])
    assert seen["admin"] == ("127.0.0.1", 9556)
    assert seen["admin_allow_hosts"] == ()
    launcher_mod.main(["--admin-host", "0.0.0.0", "--admin-allow-host", "web:9556"])
    assert seen["admin"] == ("0.0.0.0", 9556)
    assert seen["admin_allow_hosts"] == ("web:9556",)


def test_launcher_serves_the_admin_api_on_loopback(paths):
    launcher = Launcher(paths, "127.0.0.1", 0, child_argv=["sleep", "30"], admin=("127.0.0.1", 0))
    stop = threading.Event()
    t = threading.Thread(target=launcher.run, args=(stop,), daemon=True)
    t.start()
    try:
        deadline = time.time() + 10
        while launcher.admin_api is None and time.time() < deadline:
            time.sleep(0.05)
        assert launcher.admin_api is not None
        host, port = launcher.admin_api.address
        assert host == "127.0.0.1"
        code, body = ask(port, "GET", "/v0/status")
        assert code == 200
        assert body["sessions"] == "locked" and "live_verify" in body
        assert "token" not in json.dumps(body).lower()
    finally:
        stop.set()
        t.join(timeout=20)
    assert not t.is_alive()


def test_host_header_must_be_allowed_exactly(api):
    port = api.port
    assert ask(port, "GET", "/v0/health")[0] == 200
    assert ask(port, "GET", "/v0/health", host=f"localhost:{port}")[0] == 200
    assert ask(port, "GET", "/v0/health", host="web:9556")[0] == 200
    for bad in (
        "evil.example",
        f"evil.example:{port}",
        "web:9556.evil",
        "web",
        f"127.0.0.1:{port}x",
    ):
        code, body = ask(port, "GET", "/v0/health", host=bad)
        assert code == 403, bad
        assert body["error"] == "host not allowed"
    # a refused host never reaches a write stub either
    assert ask(port, "POST", "/v0/use", host="evil.example")[0] == 403


def test_write_calls_are_refused_and_touch_nothing(paths, monkeypatch):
    launcher = Launcher(paths, "127.0.0.1", 0, child_argv=["true"])
    touched = []
    monkeypatch.setattr(store, "use", lambda *a, **k: touched.append("use"))
    monkeypatch.setattr(launcher.core, "restart", lambda: touched.append("restart"))
    monkeypatch.setattr(launcher.core, "stop", lambda: touched.append("stop"))
    a = api_mod.AdminAPI(launcher, "127.0.0.1", 0)
    a.start()
    try:
        assert set(api_mod.WRITE_CALLS) >= {
            "/v0/updates/check",
            "/v0/lock/dry-run",
            "/v0/apply",
            "/v0/use",
            "/v0/rollback",
            "/v0/config",
        }
        for path in api_mod.WRITE_CALLS:
            code, body = ask(a.port, "POST", path, body=b'{"target": "previous"}')
            assert code == 501, path
            assert body["refused"] is True and body["ok"] is False
            assert ask(a.port, "GET", path)[0] == 405
    finally:
        a.stop()
    assert touched == []


def test_strict_requests(api):
    p = api.port
    assert ask(p, "GET", "/v0/nope")[0] == 404
    assert ask(p, "POST", "/v0/nope")[0] == 404
    assert ask(p, "POST", "/v0/status")[0] == 405
    assert ask(p, "PUT", "/v0/use")[0] == 405
    assert ask(p, "DELETE", "/v0/status")[0] == 405
    assert ask(p, "GET", "/v0/status?x=1")[0] == 400
    assert ask(p, "GET", "/v0/stats/summary?days=0")[0] == 400
    assert ask(p, "GET", "/v0/stats/summary?days=367")[0] == 400
    assert ask(p, "GET", "/v0/stats/summary?days=-1")[0] == 400
    assert ask(p, "GET", "/v0/stats/summary?days=abc")[0] == 400
    assert ask(p, "GET", "/v0/stats/summary?days=3&days=4")[0] == 400
    assert ask(p, "GET", "/v0/stats/recent?n=501")[0] == 400
    assert ask(p, "GET", "/v0/stats/summary?days=366")[0] == 200
    assert ask(p, "POST", "/v0/use", body=b"x" * (api_mod.MAX_BODY + 1))[0] == 413
    assert ask(p, "POST", "/v0/use?x=1")[0] == 400
    conn = http.client.HTTPConnection("127.0.0.1", p, timeout=10)
    try:
        conn.putrequest("POST", "/v0/use", skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{p}")
        conn.putheader("Content-Length", "abc")
        conn.endheaders()
        assert conn.getresponse().status == 400
    finally:
        conn.close()


def test_admin_api_answers_before_any_generation_exists(paths):
    """The settings site must work while the launcher waits for a first sync."""
    launcher = Launcher(paths, "127.0.0.1", 0, admin=("127.0.0.1", 0))
    stop = threading.Event()
    t = threading.Thread(target=launcher.run, args=(stop,), daemon=True)
    t.start()
    try:
        deadline = time.time() + 10
        while launcher.admin_api is None and time.time() < deadline:
            time.sleep(0.05)
        assert launcher.admin_api is not None
        code, body = ask(launcher.admin_api.port, "GET", "/v0/status")
        assert code == 200 and body["current"] is None
        assert launcher.core.status()["pid"] is None  # still waiting, core not started
    finally:
        stop.set()
        t.join(timeout=20)
    assert not t.is_alive()


def test_a_failing_call_is_a_500_without_details_and_the_server_lives_on(paths):
    a = api_mod.AdminAPI(View(paths, fail=True), "127.0.0.1", 0)
    a.start()
    try:
        code, body = ask(a.port, "GET", "/v0/status")
        assert code == 500
        assert body == {"ok": False, "error": "internal error (RuntimeError)"}
        assert ask(a.port, "GET", "/v0/health")[0] == 200
    finally:
        a.stop()


def test_engines_without_a_lock_or_core(api):
    code, body = ask(api.port, "GET", "/v0/engines")
    assert code == 200
    assert body["engines"] == [] and "lock_error" in body
    assert body["core"] == "not running" and body["health"] is None


def test_generations_mark_current_and_previous(api, paths, make_gen):
    make_gen("g1")
    make_gen("g2")
    store.set_current(paths, "g1")
    store.set_current(paths, "g2")
    code, body = ask(api.port, "GET", "/v0/generations")
    assert code == 200
    by_id = {g["id"]: g for g in body["generations"]}
    assert body["current"] == "g2" and by_id["g2"]["current"] and not by_id["g2"]["previous"]
    assert body["previous"] == "g1" and by_id["g1"]["previous"]


def _row(**kw) -> stats.Call:
    base: dict[str, Any] = dict(
        tool="crawl",
        format="markdown",
        domain="example.org",
        route="default",
        engines_tried=[{"engine": "http", "outcome": "ok", "wall_s": 0.2}],
        winner="http",
        winner_version="0.5.1",
        generation="g1",
        status="ok",
        chars=1000,
        tokens_est=286,
        cache_hit=False,
        cache_age_s=None,
        cost_class="free",
        credits=0.0,
        client="claude-code",
        session="abc123",
        wall_s=0.3,
    )
    base.update(kw)
    return stats.Call(**base)


def test_stats_fields_cover_every_column(api, paths):
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, _row())
    conn.close()
    code, body = ask(api.port, "GET", "/v0/stats/fields")
    assert code == 200
    assert body["fields"] == body["columns"]
    assert set(body["fields"]) == {"id", *(f for f in stats.Call.__dataclass_fields__)}


def test_stats_summary_and_recent(api, paths):
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, _row())
    stats.insert(
        conn,
        _row(
            status="error",
            winner="",
            winner_version="",
            engines_tried=[
                {"engine": "http", "outcome": "error", "wall_s": 1.0},
                {"engine": "browser", "outcome": "blocked", "wall_s": 2.0},
            ],
            cache_hit=True,
            cache_age_s=120.0,
            cost_class="paid",
            credits=1.5,
        ),
    )
    conn.close()
    code, s = ask(api.port, "GET", "/v0/stats/summary?days=7")
    assert code == 200
    assert s["totals"]["calls"] == 2 and s["totals"]["success_rate"] == 0.5
    eng = {e["engine"]: e for e in s["engines"]}
    assert eng["http"]["attempts"] == 2 and eng["http"]["wins"] == 1
    assert eng["http"]["success_rate"] == 0.5
    assert eng["browser"]["outcomes"]["blocked"]["attempts"] == 1
    assert s["cache"]["hits"] == 1 and s["cache"]["avg_age_s"] == 120.0
    assert {c["cost_class"]: c["credits"] for c in s["cost"]} == {"free": 0.0, "paid": 1.5}
    for key in ("by_tool", "by_format", "by_status", "by_route", "by_domain", "by_winner"):
        assert s[key], key
    for key in ("by_generation", "by_client", "by_session", "per_day"):
        assert s[key], key
    code, r = ask(api.port, "GET", "/v0/stats/recent?n=5")
    assert code == 200 and len(r["calls"]) == 2
    assert set(r["calls"][0]) == set(statsview.FIELDS)
    assert r["calls"][0]["engines_tried"][1]["engine"] == "browser"


def test_stats_reads_never_create_or_write_the_database(api, paths):
    code, s = ask(api.port, "GET", "/v0/stats/summary")
    assert code == 200 and s["db"] == "missing" and s["totals"] == {}
    assert ask(api.port, "GET", "/v0/stats/recent")[1]["calls"] == []
    assert not paths.stats_db.exists()
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, _row())
    conn.close()
    before = paths.stats_db.read_bytes()
    ask(api.port, "GET", "/v0/stats/summary")
    assert paths.stats_db.read_bytes() == before
    with pytest.raises(Exception, match="readonly"):
        c = statsview._open(paths.stats_db)
        assert c is not None
        c.execute("DELETE FROM calls")


def test_malformed_engines_tried_does_not_break_the_summary(api, paths):
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, _row())
    conn.execute("UPDATE calls SET engines_tried = 'not json'")
    conn.commit()
    conn.close()
    code, s = ask(api.port, "GET", "/v0/stats/summary")
    assert code == 200 and s["engines"] == [] and s["totals"]["calls"] == 1
    assert ask(api.port, "GET", "/v0/stats/recent")[1]["calls"][0]["engines_tried"] == "not json"
