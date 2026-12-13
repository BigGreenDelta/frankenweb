"""The launcher's internal admin API (S3.1)."""

import asyncio
import http.client
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from frankenweb import chains, core, readdeadline, stats, store
from frankenweb import launcher as launcher_mod
from frankenweb.admin import api as api_mod
from frankenweb.admin import statsview
from frankenweb.engines.base import EngineContext
from frankenweb.engines.scrapling import HttpEngine
from frankenweb.engines.trafilatura import MainContent
from frankenweb.launcher import Launcher
from frankenweb.secrets import TokenHolder
from frankenweb.settings import server as srv


def ask(path, method: str, url: str, body: bytes = b"", headers: dict | None = None):
    conn = UnixConn(str(path))
    try:
        conn.request(method, url, body=body or None, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else None)
    finally:
        conn.close()


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("admin", timeout=10)
        self.path_ = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(self.path_)
        self.sock = s


def raw_exchange(path, data: bytes, wait: float = 10) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(wait)
        s.connect(str(path))
        out = b""
        try:
            s.sendall(data)
            while chunk := s.recv(65536):
                out += chunk
        except ConnectionResetError, BrokenPipeError:
            pass  # a refused peer: closed before or after our request was sent
        return out


class View:
    def __init__(self, paths, fail: bool = False):
        self.paths = paths
        self.fail = fail

    def status(self) -> dict:
        if self.fail:
            raise RuntimeError("boom /secret/path")
        return {"generation": "g1", "live_verify": {"ok": True, "problems": []}}


def sock_of(paths) -> Path:
    return paths.run / "admin.sock"


@pytest.fixture
def api(paths):
    a = api_mod.AdminAPI(View(paths), sock_of(paths))
    a.start()
    yield a
    a.stop()


def tcp_listeners() -> set[int]:
    """Inodes of the TCP sockets this process listens on."""
    listening = set()
    for name in ("tcp", "tcp6"):
        f = Path("/proc/net") / name
        if f.exists():
            for line in f.read_text().splitlines()[1:]:
                cols = line.split()
                if cols[3] == "0A":  # LISTEN
                    listening.add(int(cols[9]))
    ours = set()
    for fd in Path("/proc/self/fd").iterdir():
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target.startswith("socket:["):
            ours.add(int(target[8:-1]))
    return listening & ours


def _run(launcher):
    stop = threading.Event()
    t = threading.Thread(target=launcher.run, args=(stop,), daemon=True)
    t.start()
    deadline = time.time() + 10
    while launcher.admin_api is None and time.time() < deadline:
        time.sleep(0.05)
    assert launcher.admin_api is not None
    return stop, t


def test_main_puts_the_admin_api_on_a_unix_socket(monkeypatch, tmp_path):
    seen = {}

    class Fake:
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)

        def run(self):
            pass

    monkeypatch.setattr(launcher_mod, "Launcher", Fake)
    monkeypatch.setattr(launcher_mod.hardening, "no_dumps", lambda: None)
    monkeypatch.setenv("FW_RUN", str(tmp_path / "run"))
    launcher_mod.main([])
    assert seen["admin"] == tmp_path / "run" / "admin.sock"
    assert seen["admin_peer_uid"] is None
    launcher_mod.main(["--admin-socket", "/x/admin.sock", "--admin-peer-uid", "61561"])
    assert seen["admin"] == Path("/x/admin.sock") and seen["admin_peer_uid"] == 61561
    users = {"fwworker": SimpleNamespace(pw_uid=10003)}
    monkeypatch.setattr(launcher_mod, "account", users.get)
    for uid in ("0", str(os.getuid()), "10003"):
        with pytest.raises(SystemExit):
            launcher_mod.main(["--admin-peer-uid", uid])
    assert api_mod.SOCKET_NAME == srv.ADMIN_SOCKET


def test_the_launcher_opens_no_tcp_port_for_the_admin_api(paths):
    before = tcp_listeners()
    launcher = Launcher(paths, "127.0.0.1", 0, child_argv=["sleep", "30"], admin=sock_of(paths))
    stop, t = _run(launcher)
    try:
        assert launcher.admin_api is not None
        assert launcher.admin_api.server.socket.family == socket.AF_UNIX
        assert tcp_listeners() == before
        mode = sock_of(paths).stat().st_mode
        assert stat.S_ISSOCK(mode) and (mode & 0o777) == 0o600
        code, body = ask(sock_of(paths), "GET", "/v0/status")
        assert code == 200
        assert body["sessions"] == "locked" and "live_verify" in body
        assert "token" not in json.dumps(body).lower()
    finally:
        stop.set()
        t.join(timeout=20)
    assert not t.is_alive()
    assert not sock_of(paths).exists()


PEER = """
import socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(10)
s.connect(sys.argv[1])
try:
    s.sendall(b"GET /v0/stats/recent HTTP/1.0\\r\\n\\r\\n")
    print(repr(s.recv(100)))
except (ConnectionResetError, BrokenPipeError):
    print(repr(b""))
"""


def test_only_the_allowed_uid_gets_in(paths, monkeypatch):
    """In compose the core and its fetchers run as the launcher's uid, the settings
    site as its own. A process with any other uid, like this test and a child it
    starts, is refused before a byte is read."""
    chowned = []
    monkeypatch.setattr(api_mod.os, "chown", lambda p, u, g: chowned.append((str(p), u, g)))
    other = os.getuid() + 1
    a = api_mod.AdminAPI(View(paths), sock_of(paths), allowed_uid=other)
    a.start()
    try:
        assert chowned == [(str(sock_of(paths)), other, -1)]
        assert raw_exchange(sock_of(paths), b"GET /v0/status HTTP/1.0\r\n\r\n") == b""
        done = subprocess.run(
            [sys.executable, "-c", PEER, str(sock_of(paths))],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.stdout.strip() == "b''"
        assert a.server.refused == 2
    finally:
        a.stop()


def test_the_socket_directory_must_be_ours_and_closed(tmp_path):
    d = tmp_path / "open"
    d.mkdir()
    d.chmod(0o777)
    with pytest.raises(OSError, match="writable by others"):
        api_mod.secure_socket_dir(d)
    for mode in (0o775, 0o757, 0o770):  # group write as much as other write
        d.chmod(mode)
        with pytest.raises(OSError, match="writable by others"):
            api_mod.secure_socket_dir(d)
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    with pytest.raises(OSError, match="not a plain directory"):
        api_mod.secure_socket_dir(link)
    api_mod.secure_socket_dir(tmp_path / "fresh" / "dir")


def test_the_socket_directory_must_not_belong_to_another_user(tmp_path, monkeypatch):
    # We cannot chown as a normal user, so pose as another uid: the directory is then
    # neither ours nor root's.
    real = os.getuid()
    monkeypatch.setattr(api_mod.os, "getuid", lambda: real + 1)
    with pytest.raises(OSError, match="owned by uid"):
        api_mod.secure_socket_dir(tmp_path)


def test_a_failed_peer_lookup_is_refused(paths, monkeypatch):
    def no_creds(conn):
        raise OSError("no SO_PEERCRED")

    monkeypatch.setattr(api_mod, "peer_uid", no_creds)
    a = api_mod.AdminAPI(View(paths), sock_of(paths))
    a.start()
    try:
        assert raw_exchange(sock_of(paths), b"GET /v0/status HTTP/1.0\r\n\r\n") == b""
    finally:
        a.stop()


def test_a_stale_socket_file_is_replaced(paths):
    """A launcher that died leaves admin.sock behind; the next start must not fail."""
    sock_of(paths).parent.mkdir(parents=True, exist_ok=True)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(sock_of(paths)))
    stale.close()  # the file stays, nothing listens
    a = api_mod.AdminAPI(View(paths), sock_of(paths))
    a.start()
    try:
        assert ask(sock_of(paths), "GET", "/v0/health")[0] == 200
    finally:
        a.stop()


def test_browser_requests_are_refused(api, paths):
    for hdrs in (
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Mode": "no-cors"},
    ):
        code, body = ask(sock_of(paths), "POST", "/v0/rollback", headers=hdrs)
        assert code == 403, hdrs
        assert body["error"] == "browser requests refused"
        assert ask(sock_of(paths), "GET", "/v0/status", headers=hdrs)[0] == 403
        for method in ("PUT", "DELETE", "OPTIONS"):  # refused as a browser, not as a 405
            assert ask(sock_of(paths), method, "/v0/use", headers=hdrs)[0] == 403, method


def test_write_calls_are_refused_and_touch_nothing(paths, monkeypatch):
    launcher = Launcher(paths, "127.0.0.1", 0, child_argv=["true"])
    touched = []
    monkeypatch.setattr(store, "use", lambda *a, **k: touched.append("use"))
    monkeypatch.setattr(launcher.core, "restart", lambda: touched.append("restart"))
    monkeypatch.setattr(launcher.core, "stop", lambda: touched.append("stop"))
    a = api_mod.AdminAPI(launcher, sock_of(paths))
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
            code, body = ask(sock_of(paths), "POST", path, body=b'{"target": "previous"}')
            assert code == 501, path
            assert body["refused"] is True and body["ok"] is False
            assert ask(sock_of(paths), "GET", path)[0] == 405
    finally:
        a.stop()
    assert touched == []


def test_strict_requests(api, paths):
    p = sock_of(paths)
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
    # refused on the header alone: the body is never read
    big = f"POST /v0/use HTTP/1.0\r\nContent-Length: {api_mod.MAX_BODY + 1}\r\n\r\n"
    assert raw_exchange(p, big.encode()).startswith(b"HTTP/1.0 413")
    assert ask(p, "POST", "/v0/use?x=1")[0] == 400
    for length in ("abc", "+2", "2_0", "\u0662", "-1"):
        head = f"POST /v0/use HTTP/1.0\r\nContent-Length: {length}\r\n\r\nxx"
        reply = raw_exchange(p, head.encode())
        assert reply.startswith(b"HTTP/1.0 400"), length
    head = raw_exchange(p, b"HEAD /v0/status HTTP/1.0\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 405") and head.endswith(b"\r\n\r\n")


def test_stalled_clients_are_cut_off(paths):
    assert 0 < api_mod.HANDLER_TIMEOUT_S <= 30
    a = api_mod.AdminAPI(View(paths), sock_of(paths), handler_timeout=1)
    a.start()
    try:
        started = time.monotonic()
        assert raw_exchange(sock_of(paths), b"GET /v0/stat", wait=10) == b""
        assert time.monotonic() - started < 5
        short = b"POST /v0/use HTTP/1.0\r\nContent-Length: 10\r\n\r\nab"
        assert raw_exchange(sock_of(paths), short, wait=10).startswith(b"HTTP/1.0 400")
    finally:
        a.stop()


def test_admin_api_answers_before_any_generation_exists(paths):
    """The settings site must work while the launcher waits for a first sync."""
    launcher = Launcher(paths, "127.0.0.1", 0, admin=sock_of(paths))
    stop, t = _run(launcher)
    try:
        code, body = ask(sock_of(paths), "GET", "/v0/status")
        assert code == 200 and body["current"] is None
        assert launcher.core.status()["pid"] is None  # still waiting, core not started
    finally:
        stop.set()
        t.join(timeout=20)
    assert not t.is_alive()


def test_a_failing_call_is_a_500_without_details_and_the_server_lives_on(paths):
    a = api_mod.AdminAPI(View(paths, fail=True), sock_of(paths))
    a.start()
    try:
        code, body = ask(sock_of(paths), "GET", "/v0/status")
        assert code == 500
        assert body == {"ok": False, "error": "internal error (RuntimeError)"}
        assert ask(sock_of(paths), "GET", "/v0/health")[0] == 200
    finally:
        a.stop()


def test_engines_without_a_lock_or_core(api, paths):
    code, body = ask(sock_of(paths), "GET", "/v0/engines")
    assert code == 200
    assert body["engines"] == [] and "lock_error" in body
    assert body["core"] == "not running" and body["health"] is None


def test_generations_mark_current_and_previous(api, paths, make_gen):
    make_gen("g1")
    make_gen("g2")
    store.set_current(paths, "g1")
    store.set_current(paths, "g2")
    code, body = ask(sock_of(paths), "GET", "/v0/generations")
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
    code, body = ask(sock_of(paths), "GET", "/v0/stats/fields")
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
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary?days=7")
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
    code, r = ask(sock_of(paths), "GET", "/v0/stats/recent?n=5")
    assert code == 200 and len(r["calls"]) == 2
    assert set(r["calls"][0]) == set(statsview.FIELDS)
    assert r["calls"][0]["engines_tried"][1]["engine"] == "browser"


def test_stats_reads_never_create_or_write_the_database(api, paths):
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
    assert code == 200 and s["db"] == "missing" and s["totals"] == {}
    assert ask(sock_of(paths), "GET", "/v0/stats/recent")[1]["calls"] == []
    assert not paths.stats_db.exists()
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, _row())
    conn.close()
    before = paths.stats_db.read_bytes()
    ask(sock_of(paths), "GET", "/v0/stats/summary")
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
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
    assert code == 200 and s["engines"] == [] and s["totals"]["calls"] == 1
    assert (
        ask(sock_of(paths), "GET", "/v0/stats/recent")[1]["calls"][0]["engines_tried"] == "not json"
    )


@pytest.fixture
def opened(monkeypatch) -> list[sqlite3.Connection]:
    """Every read-only connection statsview opens on this thread, to check each is closed."""
    conns: list[sqlite3.Connection] = []
    real = sqlite3.connect
    me = threading.get_ident()

    def connect(*args, **kw):
        conn = real(*args, **kw)
        if kw.get("uri") and threading.get_ident() == me:
            conns.append(conn)
        return conn

    monkeypatch.setattr(statsview.sqlite3, "connect", connect)
    return conns


def _all_closed(conns: list[sqlite3.Connection]) -> bool:
    assert conns, "no connection was opened"
    for c in conns:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            c.execute("SELECT 1")
    return True


def _reads_as_missing(db: Path) -> None:
    assert statsview.columns(db) == []
    assert statsview.summary(db, 7) == statsview.empty_summary(7)
    assert statsview.recent(db, 5) == []


@pytest.mark.parametrize("step", ["empty file", "wal before schema"])
def test_stats_reads_before_the_schema_exists(api, paths, opened, step):
    # The recorder creates stats.sqlite on its own thread: the file exists (first
    # empty, then with WAL on) before the calls table does. Until the table is
    # there, the stats read as missing, the same as when the file is absent.
    db = paths.stats_db
    db.parent.mkdir(parents=True, exist_ok=True)
    db.touch()
    writer = sqlite3.connect(db)
    try:
        if step == "wal before schema":
            writer.execute("PRAGMA journal_mode=WAL")
        _reads_as_missing(db)
        assert len(opened) == 3 and _all_closed(opened)
        code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
        assert code == 200 and s["db"] == "missing" and s["totals"] == {}
        assert ask(sock_of(paths), "GET", "/v0/stats/recent") == (
            200,
            {
                "fields": list(statsview.FIELDS),
                "calls": [],
            },
        )
        assert ask(sock_of(paths), "GET", "/v0/stats/fields")[1]["columns"] == []
        # The recorder finishes its schema on the same file: an empty table reads
        # as a database, not as missing, and real rows show up as they arrive.
        conn = stats.connect(db)
        try:
            s = statsview.summary(db, 7)
            assert s["db"] == "ok" and s["totals"]["calls"] == 0
            assert statsview.recent(db, 5) == []
            assert statsview.columns(db) == list(statsview.FIELDS)
            stats.insert(conn, _row())
            stats.insert(conn, _row(status="error", domain="example.com"))
        finally:
            conn.close()
    finally:
        writer.close()
    s = statsview.summary(db, 7)
    assert s["db"] == "ok" and s["totals"]["calls"] == 2 and s["totals"]["success_rate"] == 0.5
    assert {r["status"] for r in statsview.recent(db, 5)} == {"ok", "error"}
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
    assert code == 200 and s["db"] == "ok" and s["totals"]["calls"] == 2
    assert len(ask(sock_of(paths), "GET", "/v0/stats/recent")[1]["calls"]) == 2
    assert _all_closed(opened)


def test_unrelated_stats_read_errors_stay_visible(api, paths, opened):
    db = paths.stats_db
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"x" * 4096)  # not a database: the schema check itself fails
    for read in (statsview.columns, statsview.summary, statsview.recent):
        with pytest.raises(sqlite3.DatabaseError, match="not a database"):
            read(db)
    assert len(opened) == 3 and _all_closed(opened)
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
    assert code == 500 and s["error"] == "internal error (DatabaseError)"
    # A calls table of the wrong shape passes the schema check; its queries fail.
    db.unlink()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY)")
        conn.commit()
    opened.clear()
    for read in (statsview.summary, statsview.recent):
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            read(db)
    assert len(opened) == 2 and _all_closed(opened)
    code, s = ask(sock_of(paths), "GET", "/v0/stats/recent")
    assert code == 500 and s["error"] == "internal error (OperationalError)"


def test_the_routers_own_fetcher_cannot_reach_the_admin_api(paths, monkeypatch):
    """The review's PoC, replayed: the router's HTTP engine, in the launcher's process
    and uid (as in the web container), aimed at the admin API. It has no TCP address
    to aim at, and the socket refuses this uid even when found."""
    monkeypatch.setattr(api_mod.os, "chown", lambda p, u, g: None)  # not root here
    before = tcp_listeners()
    a = api_mod.AdminAPI(View(paths), sock_of(paths), allowed_uid=os.getuid() + 1)
    a.start()
    try:
        assert tcp_listeners() == before  # nothing new for a URL to point at
        http = HttpEngine(EngineContext("http", "x"))
        c = core.Core(
            paths=paths,
            generation="g",
            tokens=TokenHolder(),
            recorder=None,
            fetchers=[http],
            main_content=MainContent(EngineContext("trafilatura", "x")),
            # Free, as engines.toml has it: a fetcher with no known cost counts as
            # paid and DenyAll would stop it before it fetched anything.
            slots={"http": chains.Slot(http, "free")},
        )
        for url in ("http://127.0.0.1:9556/v0/status", "http://localhost:9556/v0/status"):
            env, res = asyncio.run(c.fetch(url, 5))
            assert env["status"] != "ok", env
            assert "g1" not in json.dumps(env)
            # The fetcher really ran (and failed): not skipped by the guard.
            assert [(a.step, a.engine) for a in res.attempts][:1] == [("http", "http")]
            assert res.attempts[0].outcome != "skipped"
        # The socket itself, from this uid (the core's and the engines'): refused.
        assert raw_exchange(sock_of(paths), b"GET /v0/status HTTP/1.0\r\n\r\n") == b""
        assert a.server.refused == 1
    finally:
        a.stop()


@pytest.mark.parametrize("umask", [0o002, 0o022, 0o077])
def test_a_fresh_socket_directory_is_0755_whatever_the_umask(tmp_path, umask):
    """Under umask 002 a plain mkdir gives 0775, which the directory check refuses:
    the launcher would refuse its own directory and never start the core."""
    sock = tmp_path / "fresh" / "admin" / "admin.sock"
    old = os.umask(umask)
    try:
        a = api_mod.AdminAPI(View(None), sock)
    finally:
        os.umask(old)
    try:
        assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o755
    finally:
        a.server.server_close()
    # An existing directory keeps its mode: only one we create is set.
    d = tmp_path / "mine"
    d.mkdir(mode=0o700)
    api_mod.secure_socket_dir(d)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700


def _set_tried(paths, raw: str) -> None:
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, _row())
    conn.execute(
        "UPDATE calls SET engines_tried = ? WHERE rowid = (SELECT MAX(rowid) FROM calls)", (raw,)
    )
    conn.commit()
    conn.close()


def test_string_entries_in_engines_tried_do_not_break_the_summary(api, paths):
    """json_extract on a string entry raises "malformed JSON": one foreign or old row
    would take /usage and the overview totals down until retention pruned it."""
    _set_tried(paths, json.dumps(["x", 5, None, {"engine": "a", "outcome": "ok", "wall_s": 1}]))
    _set_tried(paths, json.dumps("x"))
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
    assert code == 200, s
    assert s["totals"]["calls"] == 2
    assert [(e["engine"], e["attempts"]) for e in s["engines"]] == [("a", 1)]


def test_one_engine_over_two_steps_merges_a_weighted_mean(api, paths):
    tried = [{"step": "s1", "engine": "e", "outcome": "ok", "wall_s": 1.0}] * 2 + [
        {"step": "s2", "engine": "e", "outcome": "ok", "wall_s": 4.0}
    ]
    _set_tried(paths, json.dumps(tried))
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
    assert code == 200
    (e,) = s["engines"]
    assert e["attempts"] == 3
    assert e["outcomes"]["ok"] == {"attempts": 3, "avg_wall_s": 2.0}  # (1+1+4)/3, not 2.5
    assert {st["step"]: st["attempts"] for st in s["steps"]} == {"s1": 2, "s2": 1}


def test_rows_without_a_step_add_no_chain_step(api, paths):
    _set_tried(paths, json.dumps([{"engine": "http", "outcome": "ok", "wall_s": 0.2}]))
    code, s = ask(sock_of(paths), "GET", "/v0/stats/summary")
    assert code == 200
    assert s["steps"] == [] and [e["engine"] for e in s["engines"]] == ["http"]


def dribble(connect, gap: float = 0.4, limit: float = 8.0) -> float:
    """Send a request line, then one header line every `gap` seconds; return the
    seconds until the server closes the connection (or `limit`)."""
    s = connect()
    s.settimeout(0.05)
    start = time.monotonic()
    try:
        s.sendall(b"GET /v0/status HTTP/1.0\r\n")
        while time.monotonic() - start < limit:
            time.sleep(gap)
            try:
                s.sendall(b"X-Slow: 1\r\n")
                if s.recv(4096) == b"":
                    break
            except TimeoutError:
                continue
            except ConnectionResetError, BrokenPipeError:
                break
        return time.monotonic() - start
    finally:
        s.close()


def test_a_dribbling_client_is_cut_off_at_the_request_deadline(paths):
    """A per-read timeout alone never fires when a header line comes before each one."""
    assert 0 < readdeadline.REQUEST_DEADLINE_S <= 60
    a = api_mod.AdminAPI(View(paths), sock_of(paths), handler_timeout=1, request_deadline=2)
    a.start()

    def connect():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(sock_of(paths)))
        return s

    try:
        took = dribble(connect)
        assert 1.5 < took < 5, took
        assert ask(sock_of(paths), "GET", "/v0/health")[0] == 200  # normal calls still work
    finally:
        a.stop()
