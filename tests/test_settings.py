"""The settings site (S3.1, S3.2): access checks, CSRF, escaping and the stats pages."""

import http.client
import re
import socket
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


ENGINES = {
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
    admin = api_mod.AdminAPI(View(paths), "127.0.0.1", 0)
    posts: list[str] = []
    real_post = admin.post

    def post(path: str):
        posts.append(path)
        return real_post(path)

    admin.post = post
    admin.start()
    site = srv.SettingsSite(srv.AdminClient(f"http://127.0.0.1:{admin.port}"), "127.0.0.1", 0)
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


def session(site: srv.SettingsSite) -> tuple[str, str]:
    """A cookie and the token the site embeds for it, as a browser would get them."""
    code, hdrs, page = req(site, "GET", "/engines")
    assert code == 200
    cookie = re.match(r"fw_csrf=([0-9a-f]{32});", hdrs["set-cookie"])
    assert cookie
    token = re.search(r'name="csrf" value="([0-9a-f]{64})"', page)
    assert token
    return cookie.group(1), token.group(1)


def post(site, path, form: str, cookie: str | None, origin: str | None = "default", **extra):
    headers = {"Content-Type": "application/x-www-form-urlencoded", **extra}
    if origin == "default":
        origin = f"http://127.0.0.1:{site.port}"
    if origin is not None:
        headers["Origin"] = origin
    if cookie is not None:
        headers["Cookie"] = f"fw_csrf={cookie}"
    return req(site, "POST", path, headers, form.encode())


# --- bind ----------------------------------------------------------------------
def test_bind_is_loopback_unless_deploy_widens_it(monkeypatch):
    seen: dict[str, Any] = {}

    class Fake:
        def __init__(self, admin, host, port, origins):
            seen.update(host=host, port=port, origins=origins)
            raise srv.ConfigError("stop here")

    monkeypatch.setattr(srv, "SettingsSite", Fake)
    monkeypatch.delenv("FW_SETTINGS_BIND", raising=False)
    monkeypatch.delenv("FW_SETTINGS_ORIGINS", raising=False)
    assert srv.main([]) == 2
    assert seen == {"host": "127.0.0.1", "port": 9560, "origins": ()}
    monkeypatch.setenv("FW_SETTINGS_BIND", "0.0.0.0")
    monkeypatch.setenv("FW_SETTINGS_ORIGINS", "http://192.0.2.10:9560, http://fw.example:9560")
    srv.main([])
    assert seen["host"] == "0.0.0.0"
    assert seen["origins"] == ("http://192.0.2.10:9560", " http://fw.example:9560")


def test_the_site_listens_on_loopback_by_default(paths):
    site = srv.SettingsSite(srv.AdminClient("http://127.0.0.1:9"), port=0)
    try:
        assert site.address[0] == "127.0.0.1"
        assert site.hosts == {f"127.0.0.1:{site.port}", f"localhost:{site.port}"}
    finally:
        site.server.server_close()


def test_a_bad_origin_fails_startup_before_binding(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    admin = srv.AdminClient("http://127.0.0.1:9")
    with pytest.raises(srv.ConfigError):
        srv.SettingsSite(admin, "127.0.0.1", port, ("http://x.example:9560/path",))
    with socket.socket() as s:  # nothing bound the port
        s.bind(("127.0.0.1", port))


@pytest.mark.parametrize(
    "raw",
    [
        "*",
        "http://*.example",
        "ftp://x.example",
        "http://",
        "x.example:9560",
        "http://x.example:9560/p",
        "http://u@x.example",
        "http://x.example?q",
        "http://x.example:99999",
    ],
)
def test_parse_origin_rejects(raw):
    with pytest.raises(srv.ConfigError):
        srv.parse_origin(raw)


def test_parse_origin_normalises():
    assert srv.parse_origin("HTTP://Fw.Example:9560/") == "http://fw.example:9560"
    assert srv.parse_origin("https://fw.example:443") == "https://fw.example"
    assert srv.parse_origin("http://[::1]:9560") == "http://[::1]:9560"
    with pytest.raises(srv.ConfigError):
        srv.parse_admin_api("https://web:9556")


# --- Host and Origin -------------------------------------------------------------
def test_pages_answer_on_an_allowed_host_with_security_headers(stack):
    site, _ = stack
    code, hdrs, page = req(site, "GET", "/")
    assert code == 200
    assert "HttpOnly" in hdrs["set-cookie"] and "SameSite=Strict" in hdrs["set-cookie"]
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


def test_bad_host_or_origin_never_reaches_the_admin_api(stack):
    site, posts = stack
    cookie, token = session(site)
    form = f"csrf={token}"
    port = site.port
    cases = [
        dict(origin=None),
        dict(origin="null"),
        dict(origin="http://evil.example"),
        dict(origin=f"http://127.0.0.1:{port}.evil.example"),
        dict(origin=f"https://127.0.0.1:{port}"),
        dict(origin=f"http://127.0.0.1:{port}", **{"Sec-Fetch-Site": "cross-site"}),
    ]
    for case in cases:
        code, _, page = post(site, "/actions/rollback", form, cookie, **case)
        assert code == 403, case
    conn_host = req(
        site,
        "POST",
        "/actions/rollback",
        {"Origin": f"http://127.0.0.1:{port}", "Cookie": f"fw_csrf={cookie}"},
        form.encode(),
        host="evil.example",
    )
    assert conn_host[0] == 403
    assert posts == []
    code, _, page = post(site, "/actions/rollback", form, cookie)
    assert code == 200
    assert posts == ["/v0/rollback"]
    assert "Not done:" in page and "arrives with S3.3" in page


# --- CSRF --------------------------------------------------------------------------
def test_csrf_token_is_required_and_bound_to_the_cookie(stack):
    site, posts = stack
    cookie, token = session(site)
    other_cookie, other_token = session(site)
    assert other_cookie != cookie
    bad = [
        ("", cookie),
        ("csrf=", cookie),
        (f"csrf={token[:-1]}0" if token[-1] != "0" else f"csrf={token[:-1]}1", cookie),
        (f"csrf={other_token}", cookie),
        (f"csrf={token}", None),
        (f"csrf={token}", other_cookie),
        (f"csrf={token}", "not-hex"),
    ]
    for form, ck in bad:
        body = "&".join(x for x in (form, "engine=http") if x)
        code, _, page = post(site, "/actions/check-updates", body, ck)
        assert code == 403, (form, ck)
        assert "CSRF" in page
    assert posts == []
    code, _, page = post(site, "/actions/check-updates", f"csrf={token}&engine=http", cookie)
    assert code == 200 and posts == ["/v0/updates/check"]


def test_tokens_from_another_process_do_not_work(stack, paths):
    site, posts = stack
    cookie, _ = session(site)
    other = srv.SettingsSite(srv.AdminClient("http://127.0.0.1:9"), port=0)
    try:
        forged = other.token_for(cookie)
    finally:
        other.server.server_close()
    code, _, _ = post(site, "/actions/rollback", f"csrf={forged}", cookie)
    assert code == 403 and posts == []


def test_every_form_on_every_page_carries_the_token(stack):
    site, _ = stack
    cookie, token = session(site)
    seen_forms = 0
    for path in ("/", "/engines", "/usage", "/calls"):
        code, _, page = req(site, "GET", path, {"Cookie": f"fw_csrf={cookie}"})
        assert code == 200, path
        forms = re.findall(r"<form\b.*?</form>", page, re.S)
        for f in forms:
            assert 'method="post"' in f
            assert f'<input type="hidden" name="csrf" value="{token}">' in f, (path, f)
        seen_forms += len(forms)
    assert seen_forms >= 3  # two engines plus rollback


def test_form_posts_are_strict(stack):
    site, posts = stack
    cookie, token = session(site)
    origin = f"http://127.0.0.1:{site.port}"
    good = {"Origin": origin, "Cookie": f"fw_csrf={cookie}"}
    form = f"csrf={token}".encode()
    assert req(site, "POST", "/actions/rollback", good, form)[0] == 415
    ctype = {**good, "Content-Type": "application/x-www-form-urlencoded"}
    big = f"csrf={token}&engine={'a' * srv.MAX_FORM}".encode()
    assert req(site, "POST", "/actions/rollback", ctype, big)[0] == 413
    assert post(site, "/actions/nope", f"csrf={token}", cookie)[0] == 404
    assert post(site, "/actions/rollback", f"csrf={token}&x=1", cookie)[0] == 400
    assert post(site, "/actions/check-updates", f"csrf={token}&engine=a/b", cookie)[0] == 400
    assert post(site, "/actions/rollback", f"csrf={token}&csrf={token}", cookie)[0] == 400
    assert post(site, "/actions/rollback?x=1", f"csrf={token}", cookie)[0] == 400
    assert post(site, "/actions/rollback", f"&&csrf={token}", cookie)[0] == 400
    bad_utf8 = req(site, "POST", "/actions/rollback", ctype, b"csrf=\xff")
    assert bad_utf8[0] == 400
    assert req(site, "PUT", "/actions/rollback", ctype, form)[0] == 405
    assert req(site, "PUT", "/actions/rollback", {"Cookie": f"fw_csrf={cookie}"}, form)[0] == 403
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


def test_environment_proxies_are_ignored(stack, monkeypatch):
    """The admin API is on the stack network: an http_proxy must not see its traffic."""
    site, _ = stack
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    for var in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, f"http://127.0.0.1:{dead}")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    code, _, page = req(site, "GET", "/engines")
    assert code == 200 and "did not answer" not in page and "BSD-3-Clause" in page


def test_admin_redirects_are_not_followed():
    import http.server
    import threading

    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(302)
            self.send_header("location", "/elsewhere")
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            pass

    s = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        body, err = srv.AdminClient(f"http://127.0.0.1:{s.server_address[1]}").get("/v0/status")
        assert body is None and err and err.startswith("HTTP 302")
        assert hits == ["/v0/status"]
    finally:
        s.shutdown()
        s.server_close()


def test_admin_api_down_is_a_banner_not_a_crash(paths):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    site = srv.SettingsSite(srv.AdminClient(f"http://127.0.0.1:{dead}", timeout=2), port=0)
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
    "wall_s": 7.654,
    "ts": 1765497600.0,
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


def test_token_compare_is_constant_time(monkeypatch):
    calls = []
    real = srv.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(srv.hmac, "compare_digest", spy)
    site = srv.SettingsSite(srv.AdminClient("http://127.0.0.1:9"), port=0)
    try:
        cookie = "0" * 32
        assert site.check_token(cookie, site.token_for(cookie))
        assert not site.check_token(cookie, "f" * 64)
    finally:
        site.server.server_close()
    assert len(calls) == 2
