import json

import pytest
from starlette.testclient import TestClient

from frankenweb import core, stats
from frankenweb.engines.base import EngineContext, EngineReply, Fetcher, FetchOpts, Health
from frankenweb.engines.trafilatura import MainContent
from frankenweb.secrets import TokenHolder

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


@pytest.mark.parametrize("value", [None, "", "html", [], ["markdown", "pdf"], 3])
def test_format_is_required_and_checked(value):
    with pytest.raises(core.InputError, match="format is required"):
        core.parse_format(value)


def test_format_choices():
    assert core.parse_format("json") == ["json"]
    assert core.parse_format(["markdown", "json", "markdown"]) == ["markdown", "json"]


def test_cut_at_block_boundary():
    text = "a" * 50 + "\n\n" + "b" * 50 + "\n\n" + "c" * 50
    out, truncated = core.cut(text, 120)
    assert truncated and out.endswith("b" * 50 + "\n")
    assert core.cut(text, 10_000) == (text, False)


def _core(paths, *fetchers):
    rec = stats.Recorder(paths.stats_db)
    main = MainContent(EngineContext("trafilatura", "2.3.1"))
    c = core.Core(
        paths=paths,
        generation="gen1",
        tokens=TokenHolder(),
        recorder=rec,
        fetchers=list(fetchers),
        main_content=main,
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
    assert "truncated: true" in block and "session locked" in block
    r2 = client.post("/v0/fetch", json={"url": "https://x.test/p", "format": ["markdown", "json"]})
    md, js = r2.json()["blocks"]
    env = json.loads(js)
    assert env["engine"] == {"id": "http", "version": "1.0", "generation": "gen1"}
    assert env["status"] == "ok" and env["chars"] == len(env["markdown"]) > 400
    assert client.post("/v0/fetch", json={"url": "https://x.test/"}).status_code == 422
    rec.close()
    rows = stats.recent(paths.stats_db, 10)
    assert len(rows) == 2  # the input error is not a call
    assert {r["domain"] for r in rows} == {"x.test"}
    assert rows[0]["format"] == "markdown+json" and rows[0]["winner"] == "http"
    assert all("secret" not in json.dumps(r) for r in rows)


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
    assert env["tiers_tried"] == ["a: blocked", "b: ok"] and env["engine"]["id"] == "b"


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
