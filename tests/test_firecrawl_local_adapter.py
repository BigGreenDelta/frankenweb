"""The Firecrawl Local adapter against a fake Firecrawl Local on a loopback port."""

import asyncio
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from frankenweb import chains as chains_mod
from frankenweb.chains import Decision, GuardRequest, RequestOpts, Runner, Slot, Step
from frankenweb.engines.base import EngineContext, FetchOpts
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.engines.firecrawl_local import FirecrawlLocal, document_problem, loopback_base

PDF = {
    "success": True,
    "data": {
        "markdown": "# Paper\n\n" + "words " * 100,
        "metadata": {
            "engine": "local-pdf",
            "numPages": 2,
            "statusCode": 200,
            "contentType": "application/pdf",
            "sourceURL": "https://papers.example/a.pdf",
        },
    },
}


class Fake:
    def __init__(self) -> None:
        self.health: tuple[int, dict] = (200, {"engine": "firecrawl-local"})
        self.options: tuple[int, dict] = (501, {"code": "CLOUD_ONLY"})
        self.scrape: tuple[int, dict] = (200, PDF)
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _record(self, body: Any = None) -> None:
                fake.requests.append((self.command, self.path, dict(self.headers), body))

            def do_GET(self) -> None:
                self._record()
                self._send(*fake.health)

            def do_OPTIONS(self) -> None:
                self._record()
                self._send(*fake.options)

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                self._record(json.loads(self.rfile.read(n)))
                self._send(*fake.scrape)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def paths(self) -> list[str]:
        return [f"{m} {p}" for m, p, _h, _b in self.requests]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.close()


def engine(fake: Fake, clock=None) -> FirecrawlLocal:
    ctx = EngineContext("firecrawl-local", "0.1.1", {"base_url": f"http://127.0.0.1:{fake.port}"})
    return FirecrawlLocal(ctx, clock=clock) if clock else FirecrawlLocal(ctx)


DOCS = FetchOpts(timeout_s=5, want=frozenset({"raw"}))


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    ("spec", "ok"),
    [
        ({"base_url": "http://127.0.0.1:3002"}, ("127.0.0.1", 3002)),
        ({"base_url": "http://[::1]:3002/"}, ("::1", 3002)),
        ({"run": {"port": 4000}}, ("127.0.0.1", 4000)),
        ({"base_url": "http://localhost:3002"}, None),  # a name may resolve elsewhere
        ({"base_url": "http://10.0.0.5:3002"}, None),
        ({"base_url": "https://127.0.0.1:3002"}, None),
        ({"base_url": "http://127.0.0.1"}, None),
        ({"base_url": "http://u:p@127.0.0.1:3002"}, None),
        ({"base_url": "http://127.0.0.1:3002/v2"}, None),
        ({"base_url": "https://api.firecrawl.dev/v2"}, None),
        ({}, None),
        ({"base_url": 5}, None),
    ],
)
def test_only_a_literal_loopback_base(spec, ok):
    assert loopback_base(spec) == ok


def test_a_document_is_read_after_the_cloud_check(fake, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://10.255.255.1:9")  # never used
    monkeypatch.setenv("http_proxy", "http://10.255.255.1:9")
    e = engine(fake)
    reply = run(e.fetch("https://papers.example/a.pdf", DOCS))
    assert reply.status == "ok" and reply.markdown.startswith("# Paper")
    assert reply.content_type == "application/pdf" and reply.http_status == 200
    assert fake.paths() == ["GET /health", "OPTIONS /v2/search", "POST /v2/scrape"]
    _m, _p, headers, body = fake.requests[-1]
    assert body == {"url": "https://papers.example/a.pdf", "formats": ["markdown"], "timeout": 5000}
    assert not any(h.lower() in ("authorization", "cookie", "proxy-authorization") for h in headers)


@pytest.mark.parametrize(
    ("health", "options", "says"),
    [
        ((200, {"engine": "firecrawl-local"}), (403, {"code": "CROSS_SITE_REQUEST"}), "cloud"),
        ((200, {"engine": "firecrawl-local"}), (200, {}), "cloud"),
        ((200, {"engine": "something-else"}), (501, {"code": "CLOUD_ONLY"}), "not Firecrawl"),
        ((500, {}), (501, {"code": "CLOUD_ONLY"}), "not Firecrawl"),
    ],
)
def test_no_scrape_unless_the_cloud_hand_off_is_off(fake, health, options, says):
    fake.health, fake.options = health, options
    e = engine(fake)
    reply = run(e.fetch("https://papers.example/a.pdf", DOCS))
    assert reply.status == "failed" and says in reply.error
    assert "POST /v2/scrape" not in fake.paths()
    h = run(e.health())
    assert not h.ok


def test_not_running_is_remembered_for_a_while():
    now = [0.0]
    ctx = EngineContext("firecrawl-local", "0.1.1", {"base_url": "http://127.0.0.1:9"})
    e = FirecrawlLocal(ctx, clock=lambda: now[0])
    assert run(e.fetch("https://x.example/a.pdf", DOCS)).status == "failed"
    assert e._state[0] == "down"
    first = e._state[2]
    now[0] += 29
    run(e.fetch("https://x.example/a.pdf", DOCS))
    assert e._state[2] == first  # no new probe yet
    now[0] += 1
    run(e.fetch("https://x.example/a.pdf", DOCS))
    assert e._state[2] == 30.0


def test_a_passed_check_is_trusted_for_a_minute(fake):
    now = [0.0]
    e = engine(fake, clock=lambda: now[0])
    run(e.fetch("https://papers.example/a.pdf", DOCS))
    now[0] += 59
    run(e.fetch("https://papers.example/a.pdf", DOCS))
    assert fake.paths().count("OPTIONS /v2/search") == 1
    fake.options = (403, {"code": "CROSS_SITE_REQUEST"})  # restarted with the cloud on
    now[0] += 1
    reply = run(e.fetch("https://papers.example/a.pdf", DOCS))
    assert reply.status == "failed" and fake.paths().count("POST /v2/scrape") == 2


def page(**meta: Any) -> dict:
    data = json.loads(json.dumps(PDF))
    data["data"]["metadata"].update(meta)
    return data


@pytest.mark.parametrize(
    ("answer", "status", "says"),
    [
        ((200, {"success": True, "data": {"blocked": True, "metadata": {}}}), "blocked", "blocked"),
        ((200, page(statusCode=404)), "not_found", ""),
        ((200, page(statusCode=410)), "not_found", ""),
        ((200, page(statusCode=403)), "blocked", "HTTP 403"),
        ((200, page(statusCode=500)), "failed", "HTTP 500"),
        ((500, {"success": False, "error": "boom"}), "failed", "HTTP 500"),
        ((200, {"success": False, "code": "SCRAPE_FAILED"}), "failed", "SCRAPE_FAILED"),
        ((200, page(engine="local-html")), "failed", "not a document"),
    ],
)
def test_reply_mapping(fake, answer, status, says):
    fake.scrape = answer
    reply = run(engine(fake).fetch("https://papers.example/a.pdf", DOCS))
    assert reply.status == status and says in reply.error


def test_a_page_off_the_docs_step_is_kept(fake):
    fake.scrape = (200, page(engine="local-html", contentType="text/html"))
    reply = run(engine(fake).fetch("https://papers.example/", FetchOpts(timeout_s=5)))
    assert reply.status == "ok" and reply.markdown


@pytest.mark.parametrize(
    ("warning", "pages", "md", "problem"),
    [
        ("1 page(s) of this PDF are scanned images; no OCR", 2, "x" * 500, "scanned PDF"),
        ("2 page(s) of this PDF are scanned images", 3, "x" * 500, "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 3, "x" * 500, None),
        ("", 3, "x" * 299, "little text"),
        ("", 3, "x" * 300, None),
        ("", 1, "  \n ", "no text"),
    ],
)
def test_document_problems(warning, pages, md, problem):
    got = document_problem({"warning": warning}, {"engine": "local-pdf", "numPages": pages}, md)
    assert (got is None) if problem is None else (problem in (got or ""))


def test_office_documents_have_no_per_page_minimum():
    assert document_problem({}, {"engine": "local-document"}, "Short form") is None


def test_a_scanned_pdf_falls_through_to_the_paid_step(fake):
    """The docs step in a real runner: scanned, so the guard is asked about paid."""
    fake.scrape = (200, page(numPages=2))
    fake.scrape[1]["data"]["warning"] = "2 page(s) of this PDF are scanned images"
    fl = engine(fake)
    paid = FakeFetcher("cloud")

    class Ask:
        asked: list[GuardRequest] = []

        async def allow(self, req: GuardRequest) -> Decision:
            self.asked.append(req)
            return Decision(False, "no")

        async def spent(self, req: GuardRequest, credits: float | None) -> None:
            return None

    plan = chains_mod.http_only(["http"])
    plan = replace(
        plan,
        steps={
            **plan.steps,
            "docs": Step("docs", ("firecrawl-local",)),
            "paid": Step("paid", ("cloud",)),
        },
    )
    guard = Ask()
    runner = Runner(
        plan,
        {
            "firecrawl-local": Slot(fl, "free"),
            "cloud": Slot(paid, "paid"),
            "http": Slot(FakeFetcher("http"), "free"),
        },
        None,
        guard,
    )
    res = run(runner.run("https://papers.example/a.pdf", 5, opts=RequestOpts(ocr=True)))
    assert [a.label() for a in res.attempts][0] == "docs: error (HTTP 200)"
    assert [r.step for r in guard.asked] == ["paid"] and paid.calls == []
    assert res.status == "blocked"


def test_a_good_pdf_wins_the_docs_step(fake):
    fl = engine(fake)
    plan = chains_mod.http_only(["http"])
    plan = replace(plan, steps={**plan.steps, "docs": Step("docs", ("firecrawl-local",))})
    runner = Runner(
        plan, {"firecrawl-local": Slot(fl, "free"), "http": Slot(FakeFetcher("http"), "free")}, None
    )
    res = run(runner.run("https://papers.example/a.pdf", 5))
    assert res.status == "ok" and res.engine_id == "firecrawl-local" and res.step == "docs"
    assert res.markdown.startswith("# Paper")


def test_the_engine_entry_passes_the_s1_shape_check():
    import copy
    import tomllib
    from pathlib import Path

    from frankenweb import config

    root = Path(__file__).parent.parent
    doc = tomllib.loads((root / "engines.toml").read_text())
    cfg = config.Config(doc, False)
    assert config._shape_problems(cfg) == []
    config.validate(cfg)
    spec = next(s for s in cfg.specs() if s.id == "firecrawl-local")
    assert spec.run_mode == "server" and not spec.enabled
    assert config.licence_problem(spec) is None
    # The PR 6 proposal's keys are what the check refuses.
    for key, value in (("crate", "x"), ("recipe", "x"), ("env_deny", ["K"])):
        bad = copy.deepcopy(doc)
        bad["engines"]["firecrawl-local"][key] = value
        assert config._shape_problems(config.Config(bad, False)) == [
            f"firecrawl-local: unknown key {key!r}"
        ]
    bad = copy.deepcopy(doc)
    bad["engines"]["firecrawl-local"]["run"]["argv"] = ["{bin}/firecrawl-local"]
    assert config._shape_problems(config.Config(bad, False)) == [
        "firecrawl-local: unknown key run.'argv'"
    ]
    # In-process, the AGPL licence is refused.
    bad = copy.deepcopy(doc)
    bad["engines"]["firecrawl-local"]["run"]["mode"] = "inproc"
    with pytest.raises(config.ConfigError, match="AGPL"):
        config.validate(config.Config(bad, False))
