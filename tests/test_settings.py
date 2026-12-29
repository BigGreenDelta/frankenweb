"""The settings site (S3.1, S3.2): access checks, escaping and the stats pages."""

import http.client
import socket
import threading
import time
from typing import Any

import pytest

from frankenweb import stats
from frankenweb.admin import api as api_mod
from frankenweb.admin import statsview
from frankenweb.settings import pages
from frankenweb.settings import server as srv

XSS = "<script>alert(1)</script>"


class View:
    def __init__(self, paths):
        self.paths = paths

    def status(self) -> dict:
        return {
            "generation": "g1",
            "current": "g1",
            "previous": None,
            "core": {"state": "down", "pid": None, "failed_starts": 3, "last_error": XSS},
            "live_verify": {"generation": "g1", "ok": False, "problems": [f"venv {XSS} changed"]},
            "sessions": "locked",
        }


ENGINES: dict[str, Any] = {
    "lock": "engines.lock",
    "core": "running",
    "engines": [
        {
            "id": "http",
            "section": "engines",
            "kind": "pypi",
            "group": "core",
            "enabled": True,
            "update": "patch",
            "run_mode": "inproc",
            "licence": "BSD-3-Clause",
            "cost": "free",
            "version": "==0.5.1",
            "resolved": "scrapling==0.5.1",
        },
        {
            "id": "bin",
            "section": "engines",
            "kind": "github-release",
            "group": "bin",
            "enabled": False,
            "update": "strict",
            "run_mode": "server",
            "licence": "Apache-2.0",
            "cost": "free",
            "version": "v1.2.3",
            "resolved": None,
        },
    ],
    "health": {"http": {"ok": False, "detail": f"probe {XSS}", "at": 1765497600.0}},
}


@pytest.fixture
def stack(paths, monkeypatch):
    """A real admin API (with the engines view stubbed) and the site in front of it."""
    monkeypatch.setattr(api_mod, "engines_view", lambda _p: ENGINES)
    admin = api_mod.AdminAPI(View(paths), paths.run / "admin.sock")
    posts: list[str] = []
    real_post = admin.post

    def post(path: str):
        posts.append(path)
        return real_post(path)

    admin.post = post
    admin.start()
    site = srv.SettingsSite(srv.AdminClient(paths.run / "admin.sock"), "127.0.0.1", 0)
    site.start()
    yield site, posts
    site.stop()
    admin.stop()


def req(
    site: srv.SettingsSite,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    host: str | None = "default",
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        if host == "default":
            host = f"127.0.0.1:{site.port}"
        if host is not None:
            conn.putheader("Host", host)
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read().decode()
    finally:
        conn.close()


# --- bind ----------------------------------------------------------------------
def test_bind_is_loopback_unless_deploy_widens_it(monkeypatch):
    seen: dict[str, Any] = {}

    class Fake:
        def __init__(self, admin, host, port, origins):
            seen.update(socket=admin.path)
            seen.update(host=host, port=port, origins=origins)
            raise srv.ConfigError("stop here")

    monkeypatch.setattr(srv, "SettingsSite", Fake)
    monkeypatch.delenv("FW_SETTINGS_BIND", raising=False)
    monkeypatch.delenv("FW_SETTINGS_ORIGINS", raising=False)
    assert srv.main([]) == 2
    assert seen == {
        "host": "127.0.0.1",
        "port": 9561,
        "origins": (),
        "socket": srv.resolve().run / "admin.sock",
    }
    monkeypatch.setenv("FW_SETTINGS_BIND", "0.0.0.0")
    monkeypatch.setenv("FW_SETTINGS_ORIGINS", " http://192.0.2.10:9561 , http://fw.example:9561,")
    srv.main([])
    assert seen["host"] == "0.0.0.0"
    assert seen["origins"] == ("http://192.0.2.10:9561", "http://fw.example:9561")


def test_a_given_socket_needs_no_home(monkeypatch):
    """Compose runs the site as a uid with no passwd entry and maybe no HOME."""

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(srv, "resolve", no_home)
    monkeypatch.delenv("FW_SETTINGS_BIND", raising=False)
    with pytest.raises(RuntimeError):
        srv.main([])
    assert srv.main(["--admin-socket", "/x/admin.sock", "--allow-origin", "bad"]) == 2


def test_a_bad_bind_is_a_clean_error(capsys):
    assert srv.main(["--host", "no such host.invalid", "--port", "0"]) == 2
    assert capsys.readouterr().err.startswith("error: cannot listen on")


def test_the_site_listens_on_loopback_by_default(paths):
    site = srv.SettingsSite(srv.AdminClient("/nonexistent/admin.sock"), port=0)
    try:
        assert site.address[0] == "127.0.0.1"
        assert site.hosts == {f"127.0.0.1:{site.port}", f"localhost:{site.port}"}
    finally:
        site.server.server_close()


def test_a_bad_origin_fails_startup_before_binding(monkeypatch):
    def unexpected_bind(*args: object) -> None:
        pytest.fail("invalid origins must be rejected before binding")

    monkeypatch.setattr(srv.ThreadingHTTPServer, "server_bind", unexpected_bind)
    admin = srv.AdminClient("/nonexistent/admin.sock")
    with pytest.raises(srv.ConfigError):
        srv.SettingsSite(admin, "127.0.0.1", 0, ("http://x.example:9560/path",))


@pytest.mark.parametrize(
    "raw",
    [
        "*",
        "http://*.example",
        "ftp://x.example",
        "http://",
        "x.example:9561",
        "//x.example:9561",
        "http://x.example:9561/p",
        "http://x.example:9561/",
        "http://u@x.example",
        "http://u:p@x.example",
        "http://x.example?q",
        "http://x.example#f",
        "http://x.example:99999",
        "http://a:",
        "http://a:0",
        "http://a:09561",
        "http://a:+9561",
        "http://a b:9561",
        " http://a:9561",
        "http://a:9561 ",
        "http://a\\b:9561",
        "http://a%2e:9561",
        "http://\u00e4:9561",
        "http://\u212a.example:9561",  # Kelvin sign: lower() folds it to ASCII "k"
        "http://x.example:9561\u212a",
        "http://a\nb:9561",
        "http://a\tb:9561",
        "http://a\x00:9561",
        "http://-a.example",
        "http://a-.example",
        "http://a..example",
        "http://999.1.1.1",
        "http://1.2.3",
        "http://[::g]",
        "http://[::1",
        "http://[1:2:3]",  # brackets of a shape the pattern takes, not an IPv6 address
        "http://[:::1]:9561",
        "http://x.example:80",
        "https://x.example:443",
    ],
)
def test_parse_origin_rejects(raw):
    with pytest.raises(srv.ConfigError):
        srv.parse_origin(raw)


def test_parse_origin_keeps_what_browsers_send():
    assert srv.parse_origin("http://fw.example:9561") == "http://fw.example:9561"
    assert srv.parse_origin("HTTP://Fw.Example:9561") == "http://fw.example:9561"  # case only
    assert srv.parse_origin("https://fw.example") == "https://fw.example"
    assert srv.parse_origin("http://192.0.2.10:9561") == "http://192.0.2.10:9561"
    assert srv.parse_origin("http://[::1]:9561") == "http://[::1]:9561"
    assert srv.parse_origin("http://a:1") == "http://a:1"
    assert srv.parse_origin("http://a:65535") == "http://a:65535"


@pytest.mark.parametrize("raw", ["admin.sock", "relative/admin.sock", "/x/\x00", "/" + "a" * 120])
def test_admin_socket_path_must_be_absolute_and_short(raw):
    with pytest.raises(srv.ConfigError):
        srv.socket_path(raw)


# --- Host and Origin -------------------------------------------------------------
def test_pages_answer_on_an_allowed_host_with_security_headers(stack):
    site, _ = stack
    code, hdrs, page = req(site, "GET", "/")
    assert code == 200
    assert "set-cookie" not in hdrs
    assert "frame-ancestors 'none'" in hdrs["content-security-policy"]
    assert hdrs["x-frame-options"] == "DENY"
    assert hdrs["referrer-policy"] == "same-origin"
    assert req(site, "GET", "/", host=f"localhost:{site.port}")[0] == 200


@pytest.mark.parametrize(
    "host",
    [None, "evil.example", "evil.example:{port}", "127.0.0.1", "127.0.0.1:{port}.evil.example"],
)
@pytest.mark.parametrize("path", ["/", "/style.css", "/nope", "/calls?n=5"])
def test_any_other_host_is_refused_on_every_path(stack, host, path):
    site, _ = stack
    h = host.format(port=site.port) if host else None
    code, hdrs, page = req(site, "GET", path, host=h)
    assert code == 403
    assert "set-cookie" not in hdrs
    assert "frankenweb</strong>" not in page


def test_settings_are_read_only(stack):
    site, posts = stack
    for path in ("/", "/engines", "/usage", "/calls"):
        code, _, page = req(site, "GET", path)
        assert code == 200
        assert 'method="post"' not in page
    for path in ("/actions/check-updates", "/actions/rollback"):
        assert req(site, "POST", path)[0] == 405
        assert req(site, "GET", path)[0] == 404
    assert posts == []


def test_get_is_strict_and_side_effect_free(stack):
    site, posts = stack
    assert req(site, "GET", "/nope")[0] == 404
    assert req(site, "GET", "/?x=1")[0] == 400
    assert req(site, "GET", "/usage?days=0")[0] == 400
    assert req(site, "GET", "/usage?days=367")[0] == 400
    assert req(site, "GET", "/calls?n=abc")[0] == 400
    assert req(site, "GET", "/calls?n=5&n=6")[0] == 400
    assert req(site, "GET", "/actions/rollback")[0] == 404
    assert posts == []


# --- escaping and theme ------------------------------------------------------------
def _row(**kw: Any) -> stats.Call:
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
        chars=10,
        tokens_est=3,
        client="claude-code",
        session="abc",
        wall_s=0.3,
    )
    base.update(kw)
    return stats.Call(**base)


def test_outside_text_is_escaped_on_every_page(stack, paths):
    site, _ = stack
    conn = stats.connect(paths.stats_db)
    stats.insert(
        conn,
        _row(
            domain=XSS,
            client=XSS,
            route=XSS,
            engines_tried=[{"engine": XSS, "outcome": XSS, "wall_s": 1}],
        ),
    )
    conn.close()
    for path in ("/", "/engines", "/usage", "/calls"):
        code, _, page = req(site, "GET", path)
        assert code == 200, path
        assert "<script" not in page, path
    assert "&lt;script&gt;" in req(site, "GET", "/engines")[2]  # health detail and live_verify
    assert "&lt;script&gt;" in req(site, "GET", "/calls")[2]


def test_dark_by_default(stack):
    site, _ = stack
    code, hdrs, css = req(site, "GET", "/style.css")
    assert code == 200 and hdrs["content-type"].startswith("text/css")
    assert "color-scheme: dark" in css
    assert "prefers-color-scheme: light" not in css
    page = req(site, "GET", "/")[2]
    assert '<meta name="color-scheme" content="dark">' in page


def test_admin_api_down_is_a_banner_not_a_crash(paths):
    site = srv.SettingsSite(srv.AdminClient(paths.run / "none.sock", timeout=2), port=0)
    site.start()
    try:
        for path in ("/", "/engines", "/usage", "/calls"):
            code, _, page = req(site, "GET", path)
            assert code == 200
            assert "did not answer" in page
    finally:
        site.stop()


# --- S3.2: every field the stats collect ---------------------------------------------
SENTINELS: dict[str, Any] = {
    "tool": "tool-q1w2",
    "format": "fmt-e3r4",
    "domain": "dom-t5y6.example",
    "route": "route-u7i8",
    "winner": "win-o9p0",
    "winner_version": "9.8.7-wv",
    "generation": "gen-a1s2",
    "status": "status-d3f4",
    "chars": 987654,
    "tokens_est": 123457,
    "cache_hit": True,
    "cache_age_s": 4321.5,
    "cost_class": "class-g5h6",
    "credits": 2.75,
    "client": "client-j7k8",
    "session": "sess-l9z0",
    "corpus_request_id": "a1b2c3d4" * 8,
    "wall_s": 7.654,
    "ts": time.time() - 86400,
    "engines_tried": [
        {"engine": "eng-x1c2", "outcome": "outc-v3b4", "wall_s": 3.21},
        {"engine": "win-o9p0", "outcome": "ok", "wall_s": 4.32},
    ],
}


def test_every_stats_field_is_shown(stack, paths):
    site, _ = stack
    assert set(SENTINELS) | {"id"} == set(statsview.FIELDS), "a stats field has no sentinel"
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, stats.Call(**SENTINELS))
    conn.close()
    code, _, page = req(site, "GET", "/calls?n=20")
    assert code == 200
    for f in statsview.FIELDS:
        assert f"<th>{f}</th>" in page, f
    for f, v in SENTINELS.items():
        if f == "ts":
            assert pages.when(v) in page
        elif f == "cache_hit":
            assert "<td>hit</td>" in page
        elif f == "engines_tried":
            assert "<li>eng-x1c2: outc-v3b4 (3.21 s)</li>" in page
            assert page.index("eng-x1c2") < page.index("<li>win-o9p0")  # in the order tried
        else:
            assert f"<td>{v}</td>" in page, f
    # The usage page aggregates every field over a window that holds the sentinel row.
    code, _, usage = req(site, "GET", "/usage?days=366")
    assert code == 200
    for f in ("tool", "format", "domain", "route", "winner", "winner_version", "generation"):
        assert f"<td>{SENTINELS[f]}</td>" in usage, f
    for f in ("status", "cost_class", "client", "session"):
        assert f"<td>{SENTINELS[f]}</td>" in usage, f
    for text in ("987654", "123457", "4321.5", "<td>2.75</td>", "7.654", "eng-x1c2", "outc-v3b4"):
        assert text in usage, text
    assert pages.when(SENTINELS["ts"]) in usage
    assert "<dt>Hits</dt><dd>1</dd>" in usage
    for f in statsview.FIELDS:
        assert f in usage.split("Fields the stats collect")[1], f


def test_an_error_row_and_an_empty_database_render(stack, paths):
    site, _ = stack
    code, _, page = req(site, "GET", "/usage")
    assert code == 200 and "No stats database yet" in page
    assert req(site, "GET", "/calls")[0] == 200
    conn = stats.connect(paths.stats_db)
    stats.insert(conn, _row(status="error", winner="", winner_version="", engines_tried=[]))
    conn.close()
    for path in ("/usage", "/calls", "/"):
        assert req(site, "GET", path)[0] == 200


def raw_site(site: srv.SettingsSite, data: bytes, wait: float = 10) -> bytes:
    with socket.create_connection(("127.0.0.1", site.port), timeout=wait) as s:
        s.sendall(data)
        out = b""
        try:
            while chunk := s.recv(65536):
                out += chunk
        except ConnectionResetError:
            pass
        return out


def _headers(reply: bytes) -> dict[str, str]:
    lines = reply.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")[1:]
    return {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines)}


EXPECTED_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'none'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "cache-control": "no-store",
}


def test_every_reply_carries_every_security_header(stack):
    site, _ = stack
    host = f"127.0.0.1:{site.port}"
    replies = {
        "page": raw_site(site, f"GET / HTTP/1.0\r\nHost: {host}\r\n\r\n".encode()),
        "css": raw_site(site, f"GET /style.css HTTP/1.0\r\nHost: {host}\r\n\r\n".encode()),
        "403": raw_site(site, b"GET / HTTP/1.0\r\nHost: evil.example\r\n\r\n"),
        "404": raw_site(site, f"GET /nope HTTP/1.0\r\nHost: {host}\r\n\r\n".encode()),
        # the stdlib's own error replies, before any handler code runs
        "431": raw_site(
            site, f"GET / HTTP/1.0\r\nHost: {host}\r\nX: {'a' * 70000}\r\n\r\n".encode()
        ),
        # four words with a valid version: a 400 from parse_request itself
        "400": raw_site(site, b"GET / extra HTTP/1.0\r\n\r\n"),
    }
    assert replies["431"].startswith(b"HTTP/1.0 431")
    assert replies["400"].startswith(b"HTTP/1.0 400")
    for name, reply in replies.items():
        hdrs = _headers(reply)
        for k, v in EXPECTED_HEADERS.items():
            assert hdrs.get(k) == v, (name, k)


def test_head_sends_no_body(stack):
    site, _ = stack
    reply = raw_site(site, f"HEAD / HTTP/1.0\r\nHost: 127.0.0.1:{site.port}\r\n\r\n".encode())
    head, _, body = reply.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 200") and int(_headers(reply)["content-length"]) > 0
    assert body == b""


def test_stalled_clients_are_cut_off(paths):
    assert 0 < srv.HANDLER_TIMEOUT_S <= 30
    site = srv.SettingsSite(srv.AdminClient(paths.run / "none.sock"), port=0, handler_timeout=1)
    site.start()
    try:
        started = time.monotonic()
        assert raw_site(site, b"GET / HTT") == b""
        assert time.monotonic() - started < 5
    finally:
        site.stop()


def _attempt_rows(paths, *rows: list[dict]) -> None:
    conn = stats.connect(paths.stats_db)
    for tried_ in rows:
        stats.insert(conn, _row(engines_tried=tried_))
    conn.close()


def test_engines_tried_as_the_core_writes_it_today(stack, paths):
    """Today's core: {engine, outcome}, no wall_s."""
    site, _ = stack
    _attempt_rows(paths, [{"engine": "http", "outcome": "ok"}])
    calls = req(site, "GET", "/calls")[2]
    usage = req(site, "GET", "/usage")[2]
    assert "<li>http: ok</li>" in calls
    assert "( s)" not in calls and "None" not in calls
    assert "ok: 1</td>" in usage
    assert "avg None" not in usage and "( s)" not in usage


def test_engines_tried_as_the_fetch_chain_writes_it(stack, paths):
    """The S2.1 chain: {step, engine, outcome, wall_s}; engine is empty when none ran."""
    site, _ = stack
    _attempt_rows(
        paths,
        [
            {"step": "http", "engine": "scrapling-http", "outcome": "blocked", "wall_s": 0.25},
            {"step": "paid", "engine": "", "outcome": "skipped", "wall_s": 0.0},
        ],
        [{"step": "http", "engine": "scrapling-http", "outcome": "ok", "wall_s": 0.75}],
    )
    calls = req(site, "GET", "/calls")[2]
    assert "<li>http / scrapling-http: blocked (0.25 s)</li>" in calls
    assert "<li>paid: skipped (0 s)</li>" in calls
    assert calls.index("blocked (0.25 s)") < calls.index("paid: skipped")
    usage = req(site, "GET", "/usage")[2]
    assert "blocked: 1 (avg 0.25 s), ok: 1 (avg 0.75 s)" in usage or (
        "ok: 1 (avg 0.75 s), blocked: 1 (avg 0.25 s)" in usage
    )
    assert "<td>(no engine)</td>" in usage
    assert "<h2>Chain steps</h2>" in usage and "<td>paid</td>" in usage
    assert "None" not in usage


def test_attempt_labels():
    assert pages.attempt({"engine": "http", "outcome": "ok"}) == "http: ok"
    assert pages.attempt({"engine": "http", "outcome": "ok", "wall_s": 1.5}) == "http: ok (1.5 s)"
    assert pages.attempt({"step": "s", "engine": "s", "outcome": "ok"}) == "s: ok"
    assert pages.attempt({"step": "s", "engine": "", "outcome": "x", "wall_s": None}) == "s: x"
    assert pages.attempt({"outcome": "x", "wall_s": True}) == "?: x"
    assert pages.seconds("1") == "" and pages.seconds(None) == ""


def test_proxy_variables_set_before_the_client_change_nothing(paths, monkeypatch):
    """The review's T1: the client is built after the proxy variables are set, so a
    client that read them would go to the dead proxy and fail."""
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    admin = api_mod.AdminAPI(View(paths), paths.run / "admin.sock")
    admin.start()
    try:
        client = srv.AdminClient(paths.run / "admin.sock")
        body, err = client.get("/v0/status")
        assert err is None and body is not None and body["generation"] == "g1"
    finally:
        admin.stop()


def test_a_dribbling_client_is_cut_off_at_the_request_deadline(paths):
    site = srv.SettingsSite(
        srv.AdminClient(paths.run / "none.sock"), port=0, handler_timeout=1, request_deadline=2
    )
    site.start()
    try:
        s = socket.create_connection(("127.0.0.1", site.port))
        s.settimeout(0.05)
        start = time.monotonic()
        s.sendall(b"GET / HTTP/1.0\r\n")
        closed = False
        while time.monotonic() - start < 8:
            time.sleep(0.4)
            try:
                s.sendall(b"X-Slow: 1\r\n")
                if s.recv(4096) == b"":
                    closed = True
                    break
            except TimeoutError:
                continue
            except ConnectionResetError, BrokenPipeError:
                closed = True
                break
        s.close()
        took = time.monotonic() - start
        assert closed and 1.5 < took < 5, took
    finally:
        site.stop()


def test_an_admin_answer_that_is_not_an_object_is_a_banner(paths):
    """A list (or any non-object) from the admin API must not reach the pages, which
    read it with .get(): that would be a 500 instead of the banner."""
    path = paths.run / "odd.sock"
    path.parent.mkdir(parents=True, exist_ok=True)
    srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv_sock.bind(str(path))
    srv_sock.listen(8)
    stop = False

    def serve():
        while not stop:
            try:
                c, _ = srv_sock.accept()
            except OSError:
                return
            with c:
                c.recv(65536)
                c.sendall(b"HTTP/1.0 200 OK\r\ncontent-type: application/json\r\n\r\n[]")

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    site = srv.SettingsSite(srv.AdminClient(path), "127.0.0.1", 0)
    site.start()
    try:
        for page in ("/", "/engines", "/usage", "/calls"):
            code, _h, body = req(site, "GET", page)
            assert code == 200, page
            assert "did not answer" in body and "not a JSON object" in body, page
    finally:
        stop = True
        site.stop()
        srv_sock.close()
