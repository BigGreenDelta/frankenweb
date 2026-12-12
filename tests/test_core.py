import asyncio
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core, stats
from frankenweb.engines.base import EngineContext, EngineReply, Fetcher, FetchOpts, Health
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.paths import Paths
from frankenweb.secrets import TokenHolder

REPO_ROOT = Path(__file__).resolve().parents[1]
PAGE = (
    "<html><head><title>T &amp; Co</title></head><body><article>"
    + "".join(f"<h2>Part {i}</h2><p>{'word ' * 60}</p>" for i in range(8))
    + "</article></body></html>"
)


class FakeFetcher:
    def __init__(self, eid: str, reply: EngineReply) -> None:
        self.id, self.version, self.reply, self.calls = eid, "1.0", reply, 0

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        self.calls += 1
        return self.reply


def _core(paths, *fetchers):
    rec = stats.Recorder(paths.stats_db)
    main = MainContent(EngineContext("trafilatura", "2.4.0"))
    c = core.Core(
        paths=paths,
        generation="gen1",
        tokens=TokenHolder(),
        recorder=rec,
        fetchers=list(fetchers),
        main_content=main,
        converter=Converter(EngineContext("html-to-markdown", "4.0.3")),
        slots={f.id: chains.Slot(f, "free") for f in fetchers},
    )
    return c, rec


def test_fetch_markdown_and_json_and_stats(paths):
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/p", "text/html", html=PAGE))
    assert isinstance(ok, Fetcher)
    c, rec = _core(paths, ok)
    client = TestClient(core.make_app(c, admin=False))
    r = client.post(
        "/v0/fetch",
        json={"url": "https://x.test/p?q=secret", "format": "markdown", "max_chars": 300},
    )
    assert r.status_code == 200
    (block,) = r.json()["blocks"]
    assert block.startswith("---\nurl: ") and 'title: "T & Co"' in block
    assert "truncated: true" in block and "session locked" not in block  # no session asked
    r2 = client.post("/v0/fetch", json={"url": "https://x.test/p", "format": ["markdown", "json"]})
    md, js = r2.json()["blocks"]
    env = json.loads(js)
    assert env["engine"] == {"id": "http", "version": "1.0", "generation": "gen1", "step": "http"}
    assert env["status"] == "ok" and env["chars"] == len(env["markdown"]) > 400
    assert client.post("/v0/fetch", json={"url": "https://x.test/"}).status_code == 422
    rec.close()
    rows = stats.recent(paths.stats_db, 10)
    assert len(rows) == 3  # the input error is a call too (N4)
    assert {r["domain"] for r in rows} == {"x.test"}
    assert rows[0]["status"] == "bad_request" and rows[0]["format"] == ""
    assert rows[1]["format"] == "markdown+json" and rows[1]["winner"] == "http"
    assert env["schema_version"] == 1
    assert all("secret" not in json.dumps(r) for r in rows)


@pytest.mark.parametrize(
    ("mount", "label"),
    [
        ('<app-root id="https://hidden.test/marker"></app-root>', "<app-root>"),
        ('<div id="app-https://hidden.test/marker"></div>', "app container"),
        ("<long-marker></long-marker>", "custom element"),
        ('<div id="app-marker' + "a" * 200_000 + '"></div>', "app container"),
    ],
    ids=["url-on-tag", "url-in-id", "custom-name", "long-id"],
)
def test_mount_diagnostics_are_fixed_and_bounded(paths: Paths, mount: str, label: str) -> None:
    url = "https://x.test/"
    html = (
        "<html><head><title>T</title></head><body><p>Welcome to our office. "
        "Our new opening hours are Monday to Friday from 9 am to 6 pm.</p>"
        f"{mount}<script src=/bundle.js></script></body></html>"
    )
    c, rec = _core(paths, FakeFetcher("h", EngineReply("ok", 200, url, "text/html", html=html)))
    response = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": url, "max_chars": 20, "format": ["markdown", "json"]}
    )
    rec.close()
    md, js = response.json()["blocks"]
    assert len(md) < 1000 and len(js) < 2000
    env = json.loads(js)
    assert env["status"] == "partial" and env["truncated"]
    for field in ("warnings", "tiers_tried"):
        assert f"empty mount {label}," in env[field][0]
    (row,) = stats.recent(paths.stats_db, 10)
    assert row["status"] == "partial" and row["domain"] == "x.test"
    for output in (md, js, json.dumps(row)):
        assert "marker" not in output and "hidden.test" not in output


def test_falls_through_to_next_engine(paths):
    blocked = FakeFetcher("a", EngineReply("blocked", 403, "https://x.test/", "text/html"))
    good = FakeFetcher("b", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, blocked, good)
    env = json.loads(
        TestClient(core.make_app(c, admin=False))
        .post("/v0/fetch", json={"url": "https://x.test/", "format": "json"})
        .json()["blocks"][0]
    )
    rec.close()
    assert env["tiers_tried"] == ["http: blocked (HTTP 403)", "http: ok"]
    assert env["engine"]["id"] == "b" and env["engine"]["step"] == "http"


def test_admin_routes_only_on_admin_app(paths):
    c, rec = _core(paths)
    assert TestClient(core.make_app(c, admin=False)).get("/v0/secrets").status_code == 404
    body = TestClient(core.make_app(c, admin=True)).get("/v0/secrets").json()
    rec.close()
    assert body["sessions"] == "locked"


def test_cookie_summary_counts_only():
    raw = json.dumps(
        {
            "cookies": [
                {"domain": ".a.com", "value": "SECRET"},
                {"domain": ".b.com", "value": "SECRET"},
            ]
        }
    ).encode()
    summary = core.cookie_summary(raw)
    assert summary == {"cookies": 2, "domains": 2}
    assert "SECRET" not in json.dumps(summary)


def test_configured_sessions(monkeypatch):
    monkeypatch.setenv("SITE_SESSIONS", "AliExpress=op://v/i/f, bad=https://x, x")
    assert core.configured_sessions() == {"aliexpress": "op://v/i/f"}


class Raising(FakeFetcher):
    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        self.calls += 1
        raise RuntimeError("engine bug")


class Exploding:
    """A main-content engine that fails: the core error path, not an engine fallthrough."""

    id, version = "mc", "1"

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    def select(self, html: str, url: str) -> str:
        raise RuntimeError(f"parser bug on {url}")


def test_bad_bodies_are_input_errors_not_500(paths):
    """F10: a non-object body and a bad timeout are 422."""
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    client = TestClient(core.make_app(c, admin=False))
    assert client.post("/v0/fetch", json=["x"]).status_code == 422
    for bad in ("x", 0, 10_000, True, None):
        r = client.post(
            "/v0/fetch", json={"url": "https://x.test/", "format": "json", "timeout": bad}
        )
        assert r.status_code == 422, bad
    rec.close()


def test_engine_exception_is_a_failed_tier_with_a_row(paths):
    """F10: an engine that raises is that engine's failure; the call still gets a row."""
    bad = Raising("a", EngineReply("ok", 200, "https://x.test/", "text/html"))
    good = FakeFetcher("b", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, bad, good)
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": "https://x.test/", "format": "json"}
    )
    assert r.status_code == 200
    env = json.loads(r.json()["blocks"][0])
    assert env["tiers_tried"] == ["http: error (RuntimeError)", "http: ok"]
    assert "a: RuntimeError" in env["warnings"]
    rec.close()
    assert len(stats.recent(paths.stats_db, 10)) == 1


def test_core_error_returns_500_and_still_records(paths):
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    c.main_content = Exploding()
    client = TestClient(core.make_app(c, admin=False), raise_server_exceptions=False)
    r = client.post("/v0/fetch", json={"url": "https://x.test/", "format": "json"})
    assert r.status_code == 500 and r.json() == {"error": "internal error"}
    rec.close()
    rows = stats.recent(paths.stats_db, 10)
    assert len(rows) == 1 and rows[0]["status"] == "error" and rows[0]["domain"] == "x.test"
    # The steps that ran before the crash stay in the row (N7).
    assert ok.calls == 1
    assert [(a["step"], a["engine"]) for a in rows[0]["engines_tried"]] == [("http", "http")]


def test_bad_requests_write_a_stats_row(paths):
    """N4: bad JSON, a missing format and a non-http URL are calls; domain only when parsed."""
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    client = TestClient(core.make_app(c, admin=False))
    assert client.post("/v0/fetch", content=b"{not json").status_code == 400
    assert client.post("/v0/fetch", json={"url": "https://x.test/a?k=v"}).status_code == 422
    assert client.post("/v0/fetch", json={"url": "ftp://x", "format": "json"}).status_code == 422
    assert client.post("/v0/fetch", json=["https://x.test/"]).status_code == 422
    rec.close()
    rows = stats.recent(paths.stats_db, 10)[::-1]
    assert [r["status"] for r in rows] == ["bad_request"] * 4
    assert [r["domain"] for r in rows] == ["", "x.test", "", ""]
    assert [r["format"] for r in rows] == ["", "", "json", ""]
    assert all(r["engines_tried"] == [] and r["generation"] == "gen1" for r in rows)
    assert ok.calls == 0


def test_envelope_tokens_est_matches_the_stats_row(paths):
    """N6: the envelope carries the same estimate the stats row records."""
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": "https://x.test/", "format": ["markdown", "json"]}
    )
    md, js = r.json()["blocks"]
    env = json.loads(js)
    rec.close()
    (row,) = stats.recent(paths.stats_db, 10)
    want = stats.tokens_est(len(md), "markdown") + stats.tokens_est(len(js), "json")
    assert env["tokens_est"] == row["tokens_est"] > 0
    assert abs(env["tokens_est"] - want) <= 2  # it leaves out its own digits


def test_a_down_engine_is_tried_last_and_recovers(paths):
    """F9: one failed probe does not disable the only fetcher."""
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    c.health["http"] = {"ok": False, "detail": "boot probe failed", "at": 0}
    env = json.loads(
        TestClient(core.make_app(c, admin=False))
        .post("/v0/fetch", json={"url": "https://x.test/", "format": "json"})
        .json()["blocks"][0]
    )
    rec.close()
    assert env["status"] == "ok" and ok.calls == 1
    assert c.health["http"]["ok"] is True


def test_health_loop_rechecks(paths):
    import asyncio

    class Flaky(FakeFetcher):
        n = 0

        async def health(self) -> Health:
            Flaky.n += 1
            return Health(Flaky.n > 1)

    f = Flaky("http", EngineReply("ok", 200, "https://x.test/", "text/html"))
    c, rec = _core(paths, f)

    async def run() -> None:
        task = asyncio.create_task(c.health_loop(every_s=0.01))
        for _ in range(500):
            await asyncio.sleep(0.01)
            if Flaky.n > 1 and c.health.get("http", {}).get("ok"):
                break
        task.cancel()

    asyncio.run(run())
    rec.close()
    assert Flaky.n > 1 and c.health["http"]["ok"] is True


def test_client_and_session_headers_are_bounded(paths):
    """F22: no free text (an address, a host name, a raw session id) reaches the DB."""
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    client = TestClient(core.make_app(c, admin=False))
    headers = {"x-fw-client": "alice@example.org home-laptop", "mcp-session-id": "CANARY-abc"}
    client.post("/v0/fetch", json={"url": "https://x.test/", "format": "json"}, headers=headers)
    client.post(
        "/v0/fetch",
        json={"url": "https://x.test/", "format": "json"},
        headers={"x-fw-client": "Claude-Code", "mcp-session-id": "CANARY-abc"},
    )
    rec.close()
    rows = stats.recent(paths.stats_db, 10)
    dump = json.dumps(rows)
    assert "alice" not in dump and "CANARY" not in dump
    assert {r["client"] for r in rows} == {"other", "claude-code"}
    assert len({r["session"] for r in rows}) == 1 and len(rows[0]["session"]) == 12


def test_core_error_log_carries_no_url(paths, caplog):
    """Nit: the 500 log line names the error type and frames, never the full URL.

    The exception message carries the request URL, as many real ones do, so a handler
    that logs the message fails here (X1)."""
    url = "https://x.test/p?q=secret1"
    ok = FakeFetcher("http", EngineReply("ok", 200, url, "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    c.main_content = Exploding()
    client = TestClient(core.make_app(c, admin=False), raise_server_exceptions=False)
    with caplog.at_level("ERROR"):
        r = client.post("/v0/fetch", json={"url": url, "format": "json"})
    rec.close()
    assert r.status_code == 500
    assert "RuntimeError" in caplog.text and "html_to_markdown" in caplog.text
    assert "secret1" not in caplog.text


TRAFILATURA_TOML = """
[engines.trafilatura]
kind = "pypi"
group = "core"
package = "trafilatura"
version = "==2.4.0"
entry = "frankenweb.engines.trafilatura:MainContent"
licence = "Apache-2.0"
cost = "free"

[engines.html-to-markdown]
kind = "pypi"
group = "core"
package = "html-to-markdown"
version = "==4.0.3"
entry = "frankenweb.engines.html_to_markdown:Converter"
licence = "MIT"
cost = "free"
"""

CHAINS_TOML = """
schema = 1
[steps]
http = "http"
browser = []
stealth = []
vpn = []
docs = []
paid = []
[convert]
main_content = "trafilatura"
[chain.default]
steps = ["http", "browser", "paid"]
min_chars = 400
[chain.documents]
steps = ["docs", "paid"]
min_chars = 0
"""


def _loadable(paths, make_gen):
    engines_toml = paths.defaults / "engines.toml"
    engines_toml.write_text(engines_toml.read_text() + TRAFILATURA_TOML)
    (paths.defaults / "chains.toml").write_text(
        CHAINS_TOML.replace("[chain.default]", 'converter = "html-to-markdown"\n[chain.default]')
    )
    entry = {"run_mode": "inproc", "kind": "pypi", "group": "core"}
    make_gen(
        "g1",
        {
            "genid": "g1",
            "groups": {},
            "engines": {
                "http": {
                    **entry,
                    "resolved": "scrapling==0.5.1",
                    "entry": "frankenweb.engines.scrapling:HttpEngine",
                },
                "trafilatura": {
                    **entry,
                    "resolved": "trafilatura==2.4.0",
                    "entry": "frankenweb.engines.trafilatura:MainContent",
                },
                "html-to-markdown": {
                    **entry,
                    "resolved": "html-to-markdown==4.0.3",
                    "entry": "frankenweb.engines.html_to_markdown:Converter",
                },
            },
        },
    )


def test_load_wires_roles_chains_and_costs(paths, make_gen, monkeypatch):
    from frankenweb import chains

    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _loadable(paths, make_gen)
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert (
        set(c.slots) == {"http", "trafilatura", "html-to-markdown"}
        and c.slots["http"].cost == "free"
    )
    assert [f.id for f in c.fetchers] == ["http"] and c.main_content.id == "trafilatura"
    assert c.chains is not None and c.chains.chains["default"].steps == ("http", "browser", "paid")
    assert isinstance(c.guard, chains.DenyAll)
    assert c.converter is c.slots["html-to-markdown"].engine
    assert c.runner().converter is c.converter and c.runner().main is c.main_content
    assert len(c.engines()) == 3
    # A converter the chains name but the generation did not load stops the core.
    (paths.local / "chains.local.toml").write_text('[convert]\nconverter = "trafilatura"\n')
    with pytest.raises(chains.ChainError, match="converter trafilatura: not loaded as a converter"):
        core.Core.load(paths, "g1", TokenHolder(), None)
    # chains.local.toml merges in; a typo there stops the core at boot.
    (paths.local / "chains.local.toml").write_text("[chain.default]\nmin_chars = 50\n")
    merged = core.Core.load(paths, "g1", TokenHolder(), None).chains
    assert merged is not None and merged.chains["default"].min_chars == 50
    (paths.local / "chains.local.toml").write_text('[steps]\nhttp = "htttp"\n')
    with pytest.raises(chains.ChainError, match="htttp"):
        core.Core.load(paths, "g1", TokenHolder(), None)
    (paths.local / "chains.local.toml").unlink()
    monkeypatch.setenv("FETCH_SHELL_RATIO", "lots")
    with pytest.raises(ValueError, match="FETCH_SHELL_RATIO"):
        core.Core.load(paths, "g1", TokenHolder(), None)


@pytest.mark.parametrize("cost", ["paid", "metered"])
def test_paid_main_content_cannot_run_as_selection_fallback_or_probe(
    paths, make_gen, monkeypatch: pytest.MonkeyPatch, cost: str
) -> None:
    _loadable(paths, make_gen)
    (paths.local / "engines.local.toml").write_text(f'[engines.trafilatura]\ncost = "{cost}"\n')
    with pytest.raises(chains.ChainError, match="main_content"):
        core.Core.load(paths, "g1", TokenHolder(), None)
    (paths.defaults / "chains.toml").write_text(
        CHAINS_TOML.replace('main_content = "trafilatura"', "")
    )
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert c.paid_ids() == {"trafilatura"} and c.main_content is None
    main = c.slots["trafilatura"].engine
    monkeypatch.setattr(main, "health", lambda: pytest.fail("paid probe"))
    monkeypatch.setattr(main, "select", lambda *_: pytest.fail("paid conversion"))
    c.slots["http"].engine = FakeFetcher(
        "http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE)
    )
    c.fetchers = [c.slots["http"].engine]
    asyncio.run(c.check_health())
    assert c.health["trafilatura"]["ok"] is None
    asyncio.run(c.fetch("https://x.test/"))
    assert c.fetchers[0].calls == 1
    with pytest.raises(chains.ChainError, match="main_content"):
        assert c.chains is not None
        chains.Runner(c.chains, c.slots, main)


@pytest.mark.parametrize("cost", ["paid", "metered"])
def test_converter_requires_an_unguarded_free_role(
    paths, make_gen, monkeypatch: pytest.MonkeyPatch, cost: str
) -> None:
    _loadable(paths, make_gen)
    (paths.local / "engines.local.toml").write_text(
        f'[engines.html-to-markdown]\ncost = "{cost}"\n'
    )
    with pytest.raises(chains.ChainError, match="convert.converter"):
        core.Core.load(paths, "g1", TokenHolder(), None)
    (paths.defaults / "chains.toml").write_text(CHAINS_TOML)
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert c.converter is None and c.paid_ids() == {"html-to-markdown"}
    converter = c.slots["html-to-markdown"].engine
    monkeypatch.setattr(converter, "health", lambda: pytest.fail("paid probe"))
    asyncio.run(c.check_health())
    assert c.health["html-to-markdown"]["ok"] is None
    assert c.chains is not None
    with pytest.raises(chains.ChainError, match="convert.converter"):
        chains.Runner(c.chains, c.slots, c.main_content, converter=converter)


def test_paid_engine_never_runs_through_the_core(paths):
    """A paid engine on the chain is asked of the guard; the stub guard says no."""
    from frankenweb import chains

    blocked = FakeFetcher("http", EngineReply("blocked", 403, "https://x.test/", "text/html"))
    paid = FakeFetcher("cloud", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, blocked)
    plan = chains.http_only(["http"])
    c.chains = chains.Chains(
        steps={**plan.steps, "paid": chains.Step("paid", ("cloud",))},
        chains={**plan.chains, "default": chains.Chain("default", ("http", "paid"), 400)},
    )
    c.slots = {"cloud": chains.Slot(paid, "paid")}
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": "https://x.test/", "format": "json"}
    )
    env = json.loads(r.json()["blocks"][0])
    rec.close()
    assert paid.calls == 0 and env["status"] == "blocked" and env["cost"]["class"] == "free"
    assert env["tiers_tried"][-1].startswith("paid: skipped (paid steps are off")
    (row,) = stats.recent(paths.stats_db, 10)
    assert row["status"] == "blocked"
    assert [t["step"] for t in row["engines_tried"]] == ["http", "paid"]
    assert row["engines_tried"][1] == {
        "step": "paid",
        "engine": "cloud",
        "outcome": "skipped",
        "wall_s": 0.0,
    }


def _paid_setup(
    paths, make_gen, local_engines: str | None, repo_extra: str = "", chains_local: str = ""
):
    """The reviewer's P5 setup: a repo-paid engine, moved onto the http step locally.

    repo_extra: more engines.toml tables (a [browsers.brw] entry gets a generation
    entry too). chains_local: replaces the chains.local.toml [steps] http line."""

    def eng(eid: str, entry: str, pkg: str, ver: str, lic: str, cost: str) -> str:
        return (
            f'\n[engines.{eid}]\nkind = "pypi"\ngroup = "core"\npackage = "{pkg}"\n'
            f'version = "=={ver}"\nentry = "{entry}"\nlicence = "{lic}"\ncost = "{cost}"\n'
        )

    http_e = "frankenweb.engines.scrapling:HttpEngine"
    main_e = "frankenweb.engines.trafilatura:MainContent"
    (paths.defaults / "engines.toml").write_text(
        'schema = 1\n[defaults]\nupdate = "patch"\n'
        + eng("cloud", http_e, "scrapling[fetchers]", "0.5.1", "BSD-3-Clause", "paid")
        + eng("scrapling-http", http_e, "scrapling[fetchers]", "0.5.1", "BSD-3-Clause", "free")
        + eng("trafilatura", main_e, "trafilatura", "2.4.0", "Apache-2.0", "free")
        + repo_extra
    )
    (paths.defaults / "chains.toml").write_text(
        CHAINS_TOML.replace('http = "http"', 'http = "scrapling-http"')
    )
    if local_engines is not None:
        (paths.local / "engines.local.toml").write_text(local_engines)
    (paths.local / "chains.local.toml").write_text(chains_local or '[steps]\nhttp = "cloud"\n')
    entry = {
        "run_mode": "inproc",
        "kind": "pypi",
        "group": "core",
        "resolved": "scrapling==0.5.1",
        "entry": http_e,
    }
    make_gen(
        "g1",
        {
            "genid": "g1",
            "groups": {},
            "engines": {
                "cloud": entry,
                "scrapling-http": entry,
                "brw": entry,
                "trafilatura": {**entry, "resolved": "trafilatura==2.4.0", "entry": main_e},
            },
        },
    )


def _browser(eid: str, cost: str | None) -> str:
    """A [browsers] table with an entry point, so the core loads it like an engine."""
    return (
        f'\n[browsers.{eid}]\nkind = "pypi"\ngroup = "core"\npackage = "scrapling[fetchers]"\n'
        'version = "==0.5.1"\nentry = "frankenweb.engines.scrapling:HttpEngine"\n'
        'licence = "BSD-3-Clause"\n' + (f'cost = "{cost}"\n' if cost else "")
    )


def test_a_local_table_of_another_kind_cannot_shadow_a_paid_engine_r2(paths, make_gen, monkeypatch):
    """Reviewer P11: a local [browsers.cloud] next to the repo's paid [engines.cloud]."""
    from frankenweb import config

    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _paid_setup(paths, make_gen, _browser("cloud", "free"))
    with pytest.raises(config.ConfigError, match=r"cloud: defined in \[engines\] and \[browsers\]"):
        core.Core.load(paths, "g1", TokenHolder(), None)


def test_a_local_engines_table_cannot_shadow_a_browsers_entry_r2(paths, make_gen, monkeypatch):
    from frankenweb import config

    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _paid_setup(
        paths,
        make_gen,
        '[engines.brw]\nkind = "remote"\ncost = "free"\nlicence = "MIT"\n',
        repo_extra=_browser("brw", "paid"),
    )
    with pytest.raises(config.ConfigError, match="brw: defined in"):
        config.load(paths)


@pytest.mark.parametrize(
    ("repo_cost", "local"),
    [
        ("paid", '[browsers.brw]\ncost = "free"\n'),  # its own cost, lowered
        (None, '[browsers.brw]\ncost = "free"\n'),  # no cost is paid; free is lower
        (None, '[defaults]\ncost = "metered"\n'),  # lowered through [defaults]
    ],
)
def test_a_browsers_table_cost_cannot_be_lowered_either_r2(
    paths, make_gen, monkeypatch, repo_cost, local
):
    from frankenweb import config

    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _paid_setup(paths, make_gen, local, repo_extra=_browser("brw", repo_cost))
    with pytest.raises(config.ConfigError, match="brw: engines.local.toml may not lower cost"):
        config.load(paths)


def test_a_browsers_entry_with_no_cost_gets_a_paid_slot_m12(paths, make_gen, monkeypatch):
    """M12 (reviewer I2): [browsers] tables need no cost; the core's default keeps
    such an engine behind the guard."""
    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _paid_setup(paths, make_gen, None, repo_extra=_browser("brw", None))
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert c.slots["brw"].cost == "paid" and c.slots["scrapling-http"].cost == "free"


def test_chains_cannot_name_a_browsers_entry_i4(paths, make_gen, monkeypatch):
    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _paid_setup(
        paths,
        make_gen,
        None,
        repo_extra=_browser("brw", "free"),
        chains_local='[steps]\nhttp = "brw"\n',
    )
    with pytest.raises(chains.ChainError, match=r"brw: a \[browsers\] entry, not an engine"):
        core.Core.load(paths, "g1", TokenHolder(), None)


@pytest.mark.parametrize("lower", ["free", "free-remote", "metered"])
def test_local_engines_file_cannot_lower_a_paid_cost(paths, make_gen, monkeypatch, lower):
    """F1 (reviewer P5): a local file relabelling a repo-paid engine is refused."""
    from frankenweb import config

    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _paid_setup(paths, make_gen, f'[engines.cloud]\ncost = "{lower}"\n')
    with pytest.raises(config.ConfigError, match="cloud: engines.local.toml may not lower cost"):
        core.Core.load(paths, "g1", TokenHolder(), None)
    # The lock is built from the same merged config: it refuses too.
    with pytest.raises(config.ConfigError, match="may not lower cost"):
        config.load(paths)


def test_local_engines_file_may_raise_a_cost_and_chains_local_alone_is_denied(
    paths, make_gen, monkeypatch
):
    from frankenweb import config

    monkeypatch.delenv("FETCH_TIERS", raising=False)
    _paid_setup(paths, make_gen, '[engines.scrapling-http]\ncost = "metered"\n')
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert c.slots["cloud"].cost == "paid" and c.slots["scrapling-http"].cost == "metered"
    cloud = FakeFetcher("cloud", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c.slots["cloud"].engine = cloud
    c.fetchers = []
    res = asyncio.run(c.runner().run("https://x.test/", 5))
    assert cloud.calls == 0 and res.status == "blocked"
    assert res.tiers_tried[0].startswith("http: skipped (paid steps are off")
    # Lowering through [defaults] is caught as well.
    base = {"defaults": {"cost": "paid"}, "engines": {"x": {"kind": "pypi"}}}
    merged = {"defaults": {"cost": "free"}, "engines": {"x": {"kind": "pypi"}}}
    assert config.cost_lowered(base, merged) == [
        "x: engines.local.toml may not lower cost from 'paid' to 'free'"
    ]
    assert config.cost_lowered(base, base) == []


def test_a_fetcher_with_no_known_cost_counts_as_paid(paths):
    """N8: fail closed. A fetcher that did not come through Core.load is guarded."""
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    c.slots = {}
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": "https://x.test/", "format": "json"}
    )
    rec.close()
    env = json.loads(r.json()["blocks"][0])
    assert ok.calls == 0 and env["status"] == "blocked"
    assert chains.Slot(ok).cost == "paid"


def test_stats_row_carries_the_cost_of_a_paid_win(paths):
    """M31: the row records the cost class and credits of the engine that won."""
    import tomllib

    base = tomllib.loads((REPO_ROOT / "chains.toml").read_text())
    base["steps"].update(http=["h"], paid=["p"])
    blocked = FakeFetcher("h", EngineReply("blocked", 403, "https://x.test/", "text/html"))
    paid = FakeFetcher(
        "p", EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE, credits=2.5)
    )
    c, rec = _core(paths, blocked)
    c.chains = chains.parse(base)
    c.slots["p"] = chains.Slot(paid, "paid")

    class Yes:
        async def allow(self, req):
            return chains.Decision(True)

        async def spent(self, req, credits):
            return None

    c.guard = Yes()
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": "https://x.test/", "format": "json"}
    )
    env = json.loads(r.json()["blocks"][0])
    rec.close()
    (row,) = stats.recent(paths.stats_db, 10)
    assert env["cost"]["class"] == "paid" and env["cost"]["credits"] == 2.5
    assert row["cost_class"] == "paid" and row["credits"] == 2.5 and row["winner"] == "p"


def test_core_fetch_passes_the_request_opts_to_the_chain(paths):
    """Core.fetch threads one RequestOpts to every engine call and to the guard."""
    from frankenweb.engines import fakes
    from frankenweb.engines.base import PageWait

    blocked = fakes.FakeFetcher(
        "h", reply=EngineReply("blocked", 403, "https://x.test/", "text/html")
    )
    paid = fakes.FakeFetcher(
        "p", reply=EngineReply("ok", 200, "https://x.test/", "text/html", html=PAGE)
    )
    c, rec = _core(paths, blocked)
    c.chains = chains.http_only(["h"])
    c.chains.steps["paid"] = chains.Step("paid", ("p",))
    c.chains.chains["default"] = chains.Chain("default", ("http", "paid"), 0)
    c.slots["p"] = chains.Slot(paid, "paid")
    seen: list[chains.GuardRequest] = []

    class Yes:
        async def allow(self, req):
            seen.append(req)
            return chains.Decision(True)

        async def spent(self, req, credits):
            return None

    c.guard = Yes()
    opts = chains.RequestOpts(wait=PageWait(ms=100), fresh=True)
    env, res = asyncio.run(c.fetch("https://x.test/", 5, None, opts))
    rec.close()
    assert res.step == "paid" and env["status"] == "ok"
    assert seen[0].opts is opts and blocked.opts[0].wait == PageWait(ms=100)


# ---------------------------------------------------------------- S2.4 render hook


def test_render_options_reach_the_answer(paths):
    """fields, sections and max_chars go through envelope.render; the row counts the
    text as returned."""
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/p", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    client = TestClient(core.make_app(c, admin=False))
    r = client.post(
        "/v0/fetch",
        json={"url": "https://x.test/p", "format": "json", "fields": ["meta"]},
    )
    env = json.loads(r.json()["blocks"][0])
    assert "markdown" not in env and "blocks" not in env and env["chars_total"] > 400
    r = client.post(
        "/v0/fetch",
        json={"url": "https://x.test/p", "format": "json", "sections": ["Part 3"]},
    )
    env = json.loads(r.json()["blocks"][0])
    assert env["markdown"].startswith("## Part 3\n") and "Part 4" not in env["markdown"]
    r = client.post(
        "/v0/fetch",
        json={"url": "https://x.test/p", "format": ["json", "markdown"], "max_chars": 100},
    )
    assert r.json()["formats"] == ["markdown", "json"]
    md, js = r.json()["blocks"]
    env = json.loads(js)
    assert env["truncated"] and env["chars"] <= 100 and env["next_cursor"] is None  # no cache
    rec.close()
    rows = stats.recent(paths.stats_db, 10)
    assert rows[0]["chars"] == len(md) + len(js) and rows[0]["tokens_est"] == env["tokens_est"]


@pytest.mark.parametrize(
    "extra",
    [
        {"fields": ["nope"]},
        {"sections": []},
        {"max_chars": 0},
        {"cursor": "fw1.x.y", "fresh": True},
        {"cursor": "fw1.x.y"},
        {"cursor": "fw1.\ud800.x"},
        {"sections": ["\ud800"]},
        {"fields": ["\ud800"]},
    ],
)
def test_bad_render_options_are_input_errors_with_a_row(paths, extra):
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/p", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", content=json.dumps({"url": "https://x.test/p", "format": "json", **extra})
    )
    rec.close()
    assert r.status_code == 422 and ok.calls == 0
    (row,) = stats.recent(paths.stats_db, 10)
    assert row["status"] == "bad_request"


@pytest.mark.parametrize("fresh", [False, True])
def test_a_cursor_expired_without_the_cache_and_nothing_is_fetched(paths, fresh):
    from frankenweb.envelope import cursor
    from frankenweb.envelope.types import Cursor

    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/p", "text/html", html=PAGE))
    c, rec = _core(paths, ok)
    cur = cursor.encode(Cursor("1" * 64 + "." + "2" * 16, "2026-12-12T09:00:00Z", 10))
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch",
        json={"url": "https://x.test/p", "format": "markdown", "cursor": cur, "fresh": fresh},
    )
    rec.close()
    assert r.status_code == 410 and r.json()["error"].startswith("cursor expired: ")
    assert "fresh=true" in r.json()["error"] and ok.calls == 0
    (row,) = stats.recent(paths.stats_db, 10)
    assert row["status"] == "cursor_expired" and row["format"] == "markdown"
    assert row["domain"] == "x.test"


def test_generic_blocks_reach_the_envelope(paths):
    page = PAGE.replace(
        "</article>",
        "<p>"
        + "Some words of the closing part. " * 10
        + 'See <a href="/more">the longer guide here</a> for the rest.</p>'
        "<table><tr><th>k</th><th>v</th></tr><tr><td>a</td><td>1</td></tr></table></article>",
    )
    ok = FakeFetcher("http", EngineReply("ok", 200, "https://x.test/p", "text/html", html=page))
    c, rec = _core(paths, ok)
    r = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": "https://x.test/p", "format": ["markdown", "json"]}
    )
    rec.close()
    md, js = r.json()["blocks"]
    env = json.loads(js)
    assert {
        "type": "links",
        "items": [{"text": "the longer guide here", "href": "https://x.test/more"}],
    } in env["blocks"]
    assert {"type": "table", "caption": "", "columns": ["k", "v"], "rows": [["a", "1"]]} in env[
        "blocks"
    ]
    assert "### Links" not in md and "### Table" not in md  # both repeat the body


@pytest.mark.parametrize(
    "tag",
    [
        '<base href="http://[">',
        '<a href="http://[">a long anchor label</a>',
        '<base href="/' + "x" * 5000 + '/">',
    ],
    ids=["base", "anchor", "oversized"],
)
def test_malformed_page_urls_keep_readable_text(paths, tag):
    html = PAGE.replace("<article>", "<article>" + tag)
    fetcher = FakeFetcher(
        "http", EngineReply("ok", 200, "https://x.test/p", "text/html", html=html)
    )
    c, rec = _core(paths, fetcher)
    response = TestClient(core.make_app(c, admin=False)).post(
        "/v0/fetch", json={"url": "https://x.test/p", "format": "json"}
    )
    rec.close()
    assert response.status_code == 200
    env = json.loads(response.json()["blocks"][0])
    assert env["status"] == "ok" and "Part 3" in env["markdown"]
    if len(tag) > 4096:
        assert "skipped oversized URL" in env["warnings"]
    assert stats.recent(paths.stats_db, 1)[0]["status"] == "ok"


@pytest.mark.parametrize("tag", ["<a>", "<title>"])
def test_health_during_malformed_page_conversion(paths, tag, monkeypatch):
    import threading

    import httpx

    # Hold completion until /health responds even on machines that can
    # finish the malformed input in less than the 10 ms probe delay.
    health = threading.Event()
    run = chains.budget.run

    def gated(job, seconds):
        result = run(job, seconds)
        assert health.wait(5), "the event loop was blocked by conversion"
        return result

    monkeypatch.setattr(chains.budget, "run", gated)

    url = "https://x.test/p"
    html = PAGE.replace("<title>T &amp; Co</title>", "") + tag * 12000
    fetcher = FakeFetcher("http", EngineReply("ok", 200, url, "text/html", html=html))
    c, rec = _core(paths, fetcher)

    async def probe() -> None:
        transport = httpx.ASGITransport(app=core.make_app(c, admin=False))
        async with httpx.AsyncClient(transport=transport, base_url="https://x.test/") as client:
            page = asyncio.create_task(
                client.post("/v0/fetch", json={"url": url, "format": "json"})
            )
            await asyncio.sleep(0.01)
            assert fetcher.calls == 1
            assert (await client.get("/health")).status_code == 200
            assert not page.done(), "health waited for conversion"
            health.set()
            result = await page
            assert (
                result.status_code == 200
                and "Part 3" in json.loads(result.json()["blocks"][0])["markdown"]
            )

    try:
        asyncio.run(probe())
    finally:
        rec.close()
