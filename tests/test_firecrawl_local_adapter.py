"""The Firecrawl Local adapter against a fake Firecrawl Local on a loopback port."""

import asyncio
import json
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from frankenweb import chains as chains_mod
from frankenweb.chains import Decision, GuardRequest, RequestOpts, Runner, Slot, Step
from frankenweb.engines import firecrawl_local as fl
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
        self.health: tuple[int, dict] = (200, {"engine": "firecrawl-local", "version": "0.1.1"})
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
        ({"base_url": "http://192.0.2.5:3002"}, None),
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
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:9")  # never used
    monkeypatch.setenv("http_proxy", "http://192.0.2.1:9")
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
        ((200, {"engine": "firecrawl-local"}), (501, {"code": "CLOUD_ONLY"}), "version"),
        (
            (200, {"engine": "firecrawl-local", "version": "0.2"}),
            (501, {"code": "CLOUD_ONLY"}),
            "version",
        ),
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


def test_the_answer_size_is_bounded_across_multiple_reads(fake, monkeypatch):
    monkeypatch.setattr(fl, "CHUNK", 7)
    e = engine(fake)
    url = "https://papers.example/a.pdf"
    size = len(json.dumps(PDF).encode())
    monkeypatch.setattr(fl, "MAX_ANSWER", size)
    assert run(e.fetch(url, DOCS)).status == "ok"
    monkeypatch.setattr(fl, "MAX_ANSWER", size - 1)
    reply = run(e.fetch(url, DOCS))
    assert reply.status == "too_large" and not reply.markdown


def test_oversized_markdown_is_terminal_before_document_checks(fake):
    url = "https://papers.example/a.pdf"
    data = page(engine="local-document")
    data["data"]["markdown"] = "ééé"
    fake.scrape = (200, data)
    e = engine(fake)
    assert run(e.fetch(url, replace(DOCS, max_bytes=6))).status == "ok"
    data["data"]["metadata"]["engine"] = "local-pdf"  # too little text for a scanned PDF
    reply = run(e.fetch(url, replace(DOCS, max_bytes=5)))
    assert reply.status == "too_large" and not reply.markdown
    data["data"]["metadata"]["statusCode"] = 404
    assert run(e.fetch(url, replace(DOCS, max_bytes=5))).status == "not_found"


def test_health_rechecks_even_a_recently_healthy_service(fake):
    e = engine(fake)
    assert run(e.health()).ok
    fake.options = (403, {"code": "CROSS_SITE_REQUEST"})
    assert not run(e.health()).ok
    assert fake.paths().count("OPTIONS /v2/search") == 2


def test_cached_probe_cannot_authorize_a_reused_port(fake):
    e = engine(fake)
    assert run(e.health()).ok
    e.current = lambda: False
    assert run(e.fetch("https://papers.example/a.pdf", DOCS)).status == "failed"
    assert "POST /v2/scrape" not in fake.paths()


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
        ("", 1, "short form", None),
        ("1 page(s) of this PDF are scanned images", 1, "short form", "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 1, "## Page 1 of 1", "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 1, "## A lost fragment", "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 1, "## Short PDF title\n", None),
        ("1 page(s) of this PDF are scanned images", 1, "## Signed form\n", None),
        ("1 page(s) of this PDF are scanned images", 1, "Name Address Signature", None),
        ("1 page(s) of this PDF are scanned images", 1, "## Name\n\n## Date: 1 May", None),
        ("1 page(s) of this PDF are scanned images", 1, "Signed form Date: 1 May", None),
        ("1 page(s) of this PDF are scanned images", 1, "Name Address Sign…", "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 1, "Name Address Sign\ufffd", "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 1, "![Missing body text](x)", "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 2, "## " + "long " * 50, "scanned PDF"),
        ("1 page(s) of this PDF are scanned images", 1, "", "no text"),
        ("", 1, "  \n ", "no text"),
    ],
)
def test_document_problems(warning, pages, md, problem):
    got = document_problem({"warning": warning}, {"engine": "local-pdf", "numPages": pages}, md)
    assert (got is None) if problem is None else (problem in (got or ""))


@pytest.mark.parametrize("label", ["Page 1 of 3", "p. 1"])
def test_page_label_rejects_an_otherwise_readable_scan_heading(label: str) -> None:
    data = {"warning": "1 page(s) of this PDF are scanned images"}
    meta = {"engine": "local-pdf", "numPages": 1}
    title = "## Annual Report Summary"
    assert document_problem(data, meta, title) is None
    problem = document_problem(data, meta, f"## {label}\n\n{title}")
    assert problem and "scanned PDF" in problem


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
    assert spec.run_mode == "server" and spec.enabled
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


# ---- review R3: one total deadline per call; HTTP protocol errors are "down"


class Drip(BaseHTTPRequestHandler):
    """Passes the cloud check; drips the answer one byte at a time, never idle long."""

    drip_on = "POST"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None

    def _answer(self, status: int, body: dict) -> None:
        if self.command == self.drip_on:
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(40):  # 0.1 s apart: 4 s if nobody cuts it
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
            return
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._answer(200, {"engine": "firecrawl-local", "version": "0.1.1"})

    def do_OPTIONS(self) -> None:
        self._answer(501, {"code": "CLOUD_ONLY"})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self._answer(200, PDF)


def serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    return srv


def at(srv: ThreadingHTTPServer) -> FirecrawlLocal:
    port = srv.server_address[1]
    return FirecrawlLocal(EngineContext("fcl", "0.1.1", {"base_url": f"http://127.0.0.1:{port}"}))


def test_a_dripping_scrape_ends_at_its_deadline(monkeypatch):
    monkeypatch.setattr(fl, "SCRAPE_SLACK_S", 0.5)
    srv = serve(Drip)
    try:
        eng = at(srv)
        t0 = time.monotonic()
        r = run(eng.fetch("https://docs.example/a.pdf", FetchOpts(timeout_s=0.1, want=DOCS.want)))
        took = time.monotonic() - t0
    finally:
        srv.shutdown()
    assert r.status == "failed" and "TimeoutError" in (r.error or "")
    assert took < 0.6 + 0.5  # the deadline, not the 4 s drip


def test_a_dripping_probe_ends_at_its_deadline(monkeypatch):
    monkeypatch.setattr(fl, "PROBE_TIMEOUT_S", 0.3)

    class DripHealth(Drip):
        drip_on = "GET"

    srv = serve(DripHealth)
    try:
        eng = at(srv)
        t0 = time.monotonic()
        why = run(eng.ready())
        took = time.monotonic() - t0
    finally:
        srv.shutdown()
    assert why == "not running" and eng._state[0] == "down"
    assert took < 0.3 + 0.5


def test_the_deadline_holds_even_if_the_thread_lingers(monkeypatch):
    eng = FirecrawlLocal(EngineContext("fcl", "0", {"base_url": "http://127.0.0.1:9"}))

    def stuck(*_a: Any) -> fl.Answer:
        time.sleep(3)
        return fl.Answer(200, b"{}")

    monkeypatch.setattr(eng, "_request", stuck)

    async def go() -> tuple[str, float]:
        t0 = time.monotonic()
        try:
            await eng._call("GET", "/health", None, 0.2)
        except TimeoutError:
            return "timeout", time.monotonic() - t0
        return "answer", time.monotonic() - t0

    # (asyncio.run itself then waits for the stuck thread to finish)
    got, took = run(go())
    assert got == "timeout" and took < 1


def test_probing_and_scraping_share_the_fetch_deadline(fake, monkeypatch):
    eng = engine(fake)
    monkeypatch.setattr(fl, "SCRAPE_SLACK_S", 0.1)

    async def slow_probe():
        await asyncio.sleep(0.1)
        return None

    async def scrape(method, path, body, timeout):
        assert 0 < timeout <= 0.21
        return fl.Answer(200, json.dumps(PDF).encode())

    monkeypatch.setattr(eng, "ready", slow_probe)
    monkeypatch.setattr(eng, "_call", scrape)
    assert run(eng.fetch("https://docs.example/a.pdf", replace(DOCS, timeout_s=0.2))).status == "ok"


def test_a_server_that_does_not_speak_http_is_down():
    class Garbage(Drip):
        def do_GET(self) -> None:
            self.wfile.write(b"HELLO\r\n\r\n")

    srv = serve(Garbage)
    try:
        eng = at(srv)
        r = run(eng.fetch("https://docs.example/a.pdf", DOCS))
    finally:
        srv.shutdown()
    assert r.status == "failed" and "not running" in (r.error or "")
    assert eng._state[0] == "down"  # remembered: the next fetch does not probe again


def test_a_garbage_scrape_answer_is_a_failed_step_and_down():
    class GarbagePost(Drip):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.wfile.write(b"HELLO\r\n\r\n")

    srv = serve(GarbagePost)
    try:
        eng = at(srv)
        r = run(eng.fetch("https://docs.example/a.pdf", DOCS))
    finally:
        srv.shutdown()
    assert r.status == "failed" and "BadStatusLine" in (r.error or "")
    assert eng._state[0] == "down"


def test_dripping_headers_end_at_the_deadline(monkeypatch):
    """Only the watchdog can stop this one: http.client reads header lines whole."""
    monkeypatch.setattr(fl, "SCRAPE_SLACK_S", 0.5)

    class DripHeaders(Drip):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            try:
                self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Pad: ")
                for _ in range(40):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass

    srv = serve(DripHeaders)
    try:
        eng = at(srv)

        async def go() -> tuple[str, float]:
            t0 = time.monotonic()
            r = await eng.fetch(
                "https://docs.example/a.pdf", FetchOpts(timeout_s=0.1, want=DOCS.want)
            )
            return r.error or "", time.monotonic() - t0

        error, took = run(go())
    finally:
        srv.shutdown()
    assert "TimeoutError" in error and took < 0.6 + 0.5
