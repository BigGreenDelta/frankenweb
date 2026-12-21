"""The document deadline applies to document reads, never to an ordinary page.

An extensionless URL is an ordinary page until its reply says otherwise. Its HTTP
and VPN steps, pacing included, keep the step timeout and fall through as before.
Once a reply turns out a document, the time already spent counts against the one
request deadline, so a late discovery ends before any parser starts, with no second
download and no other reader.
"""

import asyncio
import time
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from curl_cffi import CurlECode, CurlError
from curl_cffi.requests import Headers, Response
from curl_cffi.requests.exceptions import Timeout as CurlTimeout
from scrapling.engines import static
from test_chains import ARTICLE, CONV, MAIN, SHORT, AllowAll

from frankenweb import chains, judge
from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser, FakeDocParser, FakeFetcher
from frankenweb.engines.scrapling import HttpEngine, cut_document
from frankenweb.routes import base as routes_base
from frankenweb.routes.amazon import AmazonRoute
from frankenweb.routes.base import PAGE_GRACE_S, RouteResult

ROOT = Path(__file__).parents[1]
PAGE = "https://example.invalid/article"  # no suffix: the type is unknown until a reply
HTML = EngineReply("ok", 200, PAGE, "text/html", html=ARTICLE)
PDF = EngineReply("ok", 200, PAGE, "application/pdf", raw=b"%PDF-1.7 sample")
BLOCKED = EngineReply("blocked", 403, PAGE, "text/html")
BUDGET = 1.0  # also the conversion budget of an HTML step, kept clear of load


@dataclass
class Slow(FakeFetcher):
    """Answers after delay_s, or times out at its timeout like a real client."""

    delay_s: float = 0.0
    honour: bool = True

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        if self.honour and self.delay_s >= opts.timeout_s:
            self.calls.append(url)
            self.opts.append(opts)
            await asyncio.sleep(opts.timeout_s)
            raise TimeoutError
        await asyncio.sleep(self.delay_s)
        return await super().fetch(url, opts)


class SlowRender(FakeBrowser):
    async def run_page(self, url, opts, action=None):  # noqa: ANN001, ANN201 - fake
        self.calls.append(url)
        self.opts.append(opts)
        await asyncio.sleep(opts.timeout_s)
        raise TimeoutError


class Pacer:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.waits = 0

    async def wait(self, url: str) -> float:
        self.waits += 1
        await asyncio.sleep(self.seconds)
        return self.seconds


@dataclass
class Stack:
    runner: chains.Runner
    http: FakeFetcher
    browser: FakeBrowser
    stealth: FakeBrowser
    vpn: FakeFetcher
    paid: FakeFetcher
    docling: FakeDocParser
    fallback: FakeFetcher

    def calls(self) -> dict[str, int]:
        engines = (self.http, self.browser, self.stealth, self.vpn, self.paid)
        named = {e.id: len(e.calls) for e in engines}
        return named | {"docling": len(self.docling.calls), "fallback": len(self.fallback.calls)}


def stack(
    http: FakeFetcher | None = None,
    browser: FakeBrowser | None = None,
    stealth: FakeBrowser | None = None,
    vpn: FakeFetcher | None = None,
    pacer: Pacer | None = None,
    site: dict | None = None,
) -> Stack:
    data = tomllib.loads((ROOT / "chains.toml").read_text())
    if site is not None:
        data["site"] = [site, *data.get("site", [])]
    data["steps"].update(
        http=["h"],
        browser=["b"],
        stealth="s",
        vpn={"engines": ["v"], "proxy": "env:VP", "when": "blocked_seen"},
        paid=["p"],
    )
    plan = chains.parse(data)
    assert plan.steps["docs"].engines == ("docling", "firecrawl-local")
    http = http or FakeFetcher("h", reply=HTML)
    browser = browser or FakeBrowser("b", reply=HTML)
    stealth = stealth or FakeBrowser("s", reply=HTML)
    vpn = vpn or FakeFetcher("v", reply=HTML)
    paid = FakeFetcher("p", reply=HTML)
    primary = FakeDocParser("docling", markdown="Primary text")
    fallback = FakeFetcher("firecrawl-local", reply=EngineReply("ok", 200, PAGE, markdown="Local"))
    slots = {e.id: chains.Slot(e, "free") for e in (http, browser, stealth, vpn, primary, fallback)}
    slots[paid.id] = chains.Slot(paid, "paid")
    runner = chains.Runner(
        plan,
        slots,
        MAIN,
        AllowAll(),
        env={"VP": "http://vpn.invalid:1"},
        converter=CONV,
        pacer=pacer,
    )
    return Stack(runner, http, browser, stealth, vpn, paid, primary, fallback)


def run(parts: Stack, url: str = PAGE) -> chains.ChainResult:
    async def bounded() -> chains.ChainResult:
        async with asyncio.timeout(10):
            return await parts.runner.run(url, BUDGET)

    return asyncio.run(bounded())


def no_document_reason(result: chains.ChainResult) -> None:
    reasons = [a.reason for a in result.attempts] + result.warnings
    assert not any("document" in r for r in reasons), reasons


# ---------------------------------------------------------- ordinary pages (C7)


def test_a_timed_out_http_step_falls_through_to_the_browser() -> None:
    parts = stack(http=Slow("h", reply=HTML, delay_s=5))
    result = run(parts)
    assert result.status == "ok" and result.step == "browser"
    assert [a.reason for a in result.attempts if a.step == "http"] == ["TimeoutError"]
    assert parts.calls() == dict(h=1, b=1, s=0, v=0, p=0, docling=0, fallback=0)
    no_document_reason(result)


def test_a_page_past_the_budget_still_reaches_vpn_and_paid() -> None:
    parts = stack(
        http=FakeFetcher("h", reply=BLOCKED),
        browser=SlowRender("b"),
        stealth=SlowRender("s"),
        vpn=FakeFetcher("v", reply=BLOCKED),
    )
    result = run(parts)
    assert result.status == "ok" and result.step == "paid"
    assert [a.step for a in result.attempts] == ["http", "browser", "stealth", "vpn", "paid"]
    assert parts.calls() == dict(h=1, b=1, s=1, v=1, p=1, docling=0, fallback=0)
    no_document_reason(result)


def test_pacing_past_the_budget_still_reads_a_page() -> None:
    pacer = Pacer(BUDGET * 2)
    parts = stack(pacer=pacer)
    result = run(parts)
    assert result.status == "ok" and result.step == "http" and pacer.waits == 1
    assert parts.calls() == dict(h=1, b=0, s=0, v=0, p=0, docling=0, fallback=0)
    assert parts.http.opts[0].timeout_s == BUDGET  # the step timeout, as before
    no_document_reason(result)


# ------------------------------------------------- discovered documents (B6)


def test_a_document_inside_the_budget_is_read_with_what_is_left() -> None:
    parts = stack(http=Slow("h", reply=PDF, delay_s=0.1))
    result = run(parts)
    assert result.status == "ok" and result.engine_id == "docling"
    assert parts.calls() == dict(h=1, b=0, s=0, v=0, p=0, docling=1, fallback=0)
    parse = parts.docling.opts[0]
    assert parse is not None and 0 < parse.timeout_s <= BUDGET - 0.1


@pytest.mark.parametrize("route", ["late reply", "late pacing", "vpn"])
def test_a_late_discovery_stops_before_any_reader(route: str) -> None:
    # Before the reply this is the same input as an ordinary page. The time it took
    # counts once the reply says PDF: no parser, no other reader, no second download.
    late = BUDGET * 1.5
    if route == "late reply":  # the body arrives after the budget, past the step timeout
        parts = stack(http=Slow("h", reply=PDF, delay_s=late, honour=False))
    elif route == "late pacing":
        parts = stack(http=FakeFetcher("h", reply=PDF), pacer=Pacer(late))
    else:  # renders use up the budget, then the VPN exit answers with a PDF
        parts = stack(
            http=FakeFetcher("h", reply=BLOCKED),
            browser=SlowRender("b"),
            stealth=SlowRender("s"),
            vpn=FakeFetcher("v", reply=PDF),
        )
    result = run(parts)
    assert result.status == "error" and "document deadline" in result.warnings
    last = result.attempts[-1]
    assert (last.step, last.engine, last.reason) == ("docs", "docling", "document deadline")
    want = dict(h=1, b=0, s=0, v=0, p=0, docling=0, fallback=0)
    if route == "vpn":
        want |= dict(b=1, s=1, v=1)
    assert parts.calls() == want


class Timeline:
    """When each piece of work starts: engine calls, pacing and guard questions."""

    def __init__(self, parts: Stack) -> None:
        self.starts: list[tuple[float, str]] = []
        self.returns: list[tuple[float, str, EngineReply]] = []
        for engine in (parts.http, parts.vpn, parts.paid, parts.fallback):
            self._wrap(engine, "fetch", engine.id)
        for engine in (parts.browser, parts.stealth):
            self._wrap(engine, "run_page", engine.id)
        self._wrap(parts.docling, "parse", parts.docling.id)
        pacer = parts.runner.pacer
        if pacer is not None:
            self._wrap(pacer, "wait", "pacing")
        self._wrap(parts.runner.guard, "allow", "guard")

    def _wrap(self, owner: object, method: str, name: str) -> None:
        original = getattr(owner, method)

        async def recorded(*args: object, **kw: object) -> object:
            self.starts.append((time.monotonic(), name))
            out = await original(*args, **kw)
            if isinstance(out, EngineReply):
                self.returns.append((time.monotonic(), name, out))
            return out

        setattr(owner, method, recorded)

    def discovery(self) -> float:
        """When the first reply that is a PDF came back."""
        return next(t for t, _, reply in self.returns if reply.content_type == "application/pdf")


@pytest.mark.parametrize("route", ["late reply", "late pacing", "vpn"])
def test_no_work_starts_after_a_late_discovery(route: str) -> None:
    # Not a wall limit: the stub may take as long as it likes. Once its reply names
    # a PDF past the deadline, nothing else starts, paced, asked or parsed.
    late = BUDGET * 1.5
    pacer = Pacer(late if route == "late pacing" else 0)
    if route == "late reply":
        parts = stack(http=Slow("h", reply=PDF, delay_s=late, honour=False), pacer=pacer)
    elif route == "late pacing":
        parts = stack(http=FakeFetcher("h", reply=PDF), pacer=pacer)
    else:
        parts = stack(
            http=FakeFetcher("h", reply=BLOCKED),
            browser=SlowRender("b"),
            stealth=SlowRender("s"),
            vpn=FakeFetcher("v", reply=PDF),
            pacer=pacer,
        )
    timeline = Timeline(parts)
    started = time.monotonic()
    result = run(parts)
    found = timeline.discovery()
    # The time before the discovery counts: it is already past the deadline.
    assert found - started >= BUDGET
    assert result.status == "error" and result.attempts[-1].reason == "document deadline"
    assert [name for t, name in timeline.starts if t >= found] == []
    assert not parts.docling.opts and not asked(parts)
    assert pacer.waits == (4 if route == "vpn" else 1)  # once per step before it


class Render(FakeBrowser):
    """A render that answers blocked after a fixed share of the budget."""

    async def run_page(self, url, opts, action=None):  # noqa: ANN001, ANN201 - fake
        self.calls.append(url)
        self.opts.append(opts)
        await asyncio.sleep(BUDGET * 0.3)
        return BLOCKED


def test_a_document_found_after_earlier_steps_is_read_with_what_they_left() -> None:
    # Two renders spend 0.6 of the budget, then the VPN exit answers with a PDF.
    # The parser gets what is left of the deadline counted from the chain start,
    # not a fresh step timeout.
    parts = stack(
        http=FakeFetcher("h", reply=BLOCKED),
        browser=Render("b"),
        stealth=Render("s"),
        vpn=FakeFetcher("v", reply=PDF),
    )
    timeline = Timeline(parts)
    started = time.monotonic()
    result = run(parts)
    assert result.status == "ok" and result.engine_id == "docling"
    assert parts.calls() == dict(h=1, b=1, s=1, v=1, p=0, docling=1, fallback=0)
    parse = parts.docling.opts[0]
    assert timeline.discovery() - started >= BUDGET * 0.6
    assert parse is not None and 0 < parse.timeout_s <= BUDGET - BUDGET * 0.6
    assert not asked(parts)


# ------------------------------------ a timed-out reply that names a document (B1)
# The real HTTP engine runs; only curl's transfer is replaced. curl keeps the final
# response's headers and the bytes received so far on its timeout error.


class Wire(FakeFetcher):
    """The real Scrapling engine under a fake engine id, counting its calls."""

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        self.calls.append(url)
        self.opts.append(opts)
        return await HttpEngine(EngineContext(self.id, "0.5.1")).fetch(url, opts)


def cut_transfer(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    mime: str,
    received: bytes,
    late: bool = True,
) -> list[float]:
    """curl times out after a final response with these headers and bytes. late: at
    the transfer timeout, as curl does; otherwise at once."""
    seen: list[float] = []

    async def request(self: object, method: str, **kw: object) -> Response:
        timeout = kw["timeout"]
        assert isinstance(timeout, float) and not kw.get("stream")
        seen.append(timeout)
        resp = Response()
        resp.status_code = status
        resp.url = PAGE
        resp.headers = Headers({"content-type": mime} if mime else {})
        resp.content = received
        if late:
            await asyncio.sleep(timeout)
        raise CurlTimeout("Operation timed out", CurlECode.OPERATION_TIMEDOUT, resp)

    monkeypatch.setattr(static.AsyncCurlSession, "request", request)
    return seen


def transport(via: str) -> Stack:
    if via == "http":
        return stack(http=Wire("h"))
    return stack(
        http=FakeFetcher("h", reply=BLOCKED),
        browser=FakeBrowser("b", reply=BLOCKED),
        stealth=FakeBrowser("s", reply=BLOCKED),
        vpn=Wire("v"),
    )


def asked(parts: Stack) -> list[tuple[str, str, str]]:
    guard = parts.runner.guard
    assert isinstance(guard, AllowAll)
    return guard.asked


def reached(via: str, paid: int = 0) -> dict[str, int]:
    calls = dict(h=1, b=0, s=0, v=0, p=paid, docling=0, fallback=0)
    return calls | (dict(b=1, s=1, v=1) if via == "vpn" else {})


EVIDENCE = {
    "headers alone": (200, "application/pdf", b""),
    "magic alone": (200, "text/plain", b"%PDF-1.7 cut"),
    "magic, no type": (200, "", b"%PDF-1.7 cut"),
    "range, type and magic": (206, "application/pdf", b"%PDF-1.7 cut"),
    "203, type alone": (203, "application/pdf", b""),
    "office type alone": (200, "application/vnd.ms-excel.sheet.macroEnabled.12", b""),
    "alias image/pdf alone": (200, "image/pdf", b""),
    "alias application/nappdf alone": (200, "application/nappdf", b""),
    "alias application/x-msword alone": (200, "application/x-msword", b""),
    "compatibility text/pdf alone": (200, "text/pdf", b""),
}


@pytest.mark.parametrize("via", ["http", "vpn"])
@pytest.mark.parametrize("evidence", list(EVIDENCE))
def test_a_timed_out_document_reply_stops_the_chain(
    monkeypatch: pytest.MonkeyPatch, via: str, evidence: str
) -> None:
    seen = cut_transfer(monkeypatch, *EVIDENCE[evidence])
    parts = transport(via)
    result = run(parts)
    assert result.status == "error"
    assert result.warnings[-2:] == [f"{via}: error (document deadline)", "document deadline"]
    last = result.attempts[-1]
    assert (last.step, last.outcome, last.reason) == (via, "error", "document deadline")
    # Identified: no parser, no other reader, no retry, no paid step, no guard.
    assert parts.calls() == reached(via) and seen == [BUDGET]
    assert not asked(parts)


@pytest.mark.parametrize("mime", ["application/pdf", "text/pdf"])
@pytest.mark.parametrize("via", ["http", "vpn"])
def test_a_document_cut_before_the_deadline_is_still_final(
    monkeypatch: pytest.MonkeyPatch, via: str, mime: str
) -> None:
    # A transport that stops early leaves budget, but the document is identified.
    cut_transfer(monkeypatch, 200, mime, b"", late=False)
    parts = transport(via)
    result = run(parts)
    assert result.status == "error"
    assert result.warnings[-2:] == [f"{via}: error (document timeout)", "document timeout"]
    assert result.attempts[-1].reason == "document timeout"
    assert parts.calls() == reached(via) and not asked(parts)


class CountingDenyAll(chains.DenyAll):
    """The free-only guard, counting every question it is asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []

    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        self.asked.append((req.step, req.engine_id, req.cost))
        return await super().allow(req)


@pytest.mark.parametrize("late", [True, False], ids=["at-deadline", "early"])
@pytest.mark.parametrize("paid", [True, False], ids=["paid-enabled", "free-only"])
@pytest.mark.parametrize("via", ["http", "vpn"])
def test_a_cut_text_pdf_reply_ends_on_its_first_identified_response(
    monkeypatch: pytest.MonkeyPatch, via: str, paid: bool, late: bool
) -> None:
    # text/pdf with no bytes at all: the exact compatibility value names the PDF
    # on its own (C7 B1). No parser, no retry, no other reader, no guard question
    # and no paid step, whether paid steps are on or the request is free-only.
    seen = cut_transfer(monkeypatch, 200, "text/pdf", b"", late=late)
    parts = transport(via)
    allowing, refusing = parts.runner.guard, CountingDenyAll()
    assert isinstance(allowing, AllowAll)
    if not paid:
        del parts.runner.engines["p"]
        parts.runner.guard = refusing
    result = run(parts)
    reason = "document deadline" if late else "document timeout"
    assert result.status == "error" and result.warnings[-2:] == [f"{via}: error ({reason})", reason]
    denied = [("http", "blocked", "HTTP 403"), ("browser", "blocked", "HTTP 403")]
    denied += [("stealth", "blocked", "HTTP 403")]
    before = denied if via == "vpn" else []
    got = [(a.step, a.outcome, a.reason) for a in result.attempts]
    assert got == [*before, (via, "error", reason)]
    assert parts.calls() == reached(via) and len(seen) == 1
    if late:
        assert seen == [BUDGET]
    assert allowing.asked == [] and refusing.asked == []


GENERIC = {
    "html": (200, "text/html", b"<html><body>cut"),
    "no response": (0, "", b""),
    "pdf behind a redirect": (302, "application/pdf", b"%PDF-1.7"),
    "pdf error page": (500, "application/pdf", b"%PDF-1.7"),
    "pdf with no content": (204, "application/pdf", b""),
    "html naming a pdf file": (200, 'text/html; name="pdf-viewer.html"', b"<html>cut"),
    "html with a pdf profile": (200, 'text/html; profile="https://example.invalid/pdf"', b"<html>"),
    "a type that only mentions pdf": (200, "application/x-pdf-viewer+html", b"<html>"),
    "html naming an alias": (200, 'text/html; name="image/pdf"', b"<html>cut"),
    "a type that contains an alias": (200, "application/x-msword-viewer", b"<html>"),
    "html naming text/pdf": (200, 'text/html; name="text/pdf"', b"<html>cut"),
    "a close spelling of text/pdf": (200, "text/x-pdf", b"<html>"),
    "a type that extends text/pdf": (200, "text/pdf-viewer", b"<html>"),
}


@pytest.mark.parametrize("via", ["http", "vpn"])
@pytest.mark.parametrize("case", list(GENERIC))
def test_an_ordinary_timeout_still_falls_through(
    monkeypatch: pytest.MonkeyPatch, via: str, case: str
) -> None:
    cut_transfer(monkeypatch, *GENERIC[case])
    parts = transport(via)
    if via == "http":
        parts.browser.reply = BLOCKED
        parts.stealth.reply = BLOCKED
        parts.vpn.reply = BLOCKED
    result = run(parts)
    assert result.status == "ok" and result.step == "paid"
    cut = [a for a in result.attempts if a.step == via]
    assert [(a.outcome, a.reason) for a in cut] == [("error", "request timed out")]
    assert parts.calls() == reached(via, paid=1) | dict(b=1, s=1, v=1)
    assert asked(parts) == [("paid", "p", "paid")]
    no_document_reason(result)


@pytest.mark.parametrize("mime", ["text/html", 'text/html; name="pdf-viewer.html"'])
def test_an_html_timeout_recovers_in_the_browser_whatever_its_parameters(
    monkeypatch: pytest.MonkeyPatch, mime: str
) -> None:
    # The paired control: a parameter that names a file is not the media type.
    cut_transfer(monkeypatch, 200, mime, b"<html><p>Page")
    parts = transport("http")
    result = run(parts)
    assert result.status == "ok" and result.step == "browser"
    assert [(a.step, a.reason) for a in result.attempts] == [
        ("http", "request timed out"),
        ("browser", ""),
    ]
    assert parts.calls() == dict(h=1, b=1, s=0, v=0, p=0, docling=0, fallback=0)
    assert not asked(parts)
    no_document_reason(result)


@pytest.mark.parametrize("via", ["http", "vpn"])
def test_cancellation_during_a_document_transfer(monkeypatch: pytest.MonkeyPatch, via: str) -> None:
    cut_transfer(monkeypatch, 200, "application/pdf", b"%PDF-1.7")
    parts = transport(via)
    attempts: list[chains.Attempt] = []

    async def cancelled() -> None:
        async with asyncio.timeout(0.1):
            await parts.runner.run(PAGE, BUDGET, attempts)

    with pytest.raises(TimeoutError):
        asyncio.run(cancelled())
    assert (attempts[-1].step, attempts[-1].reason) == (via, "cancelled")
    assert parts.calls() == reached(via) and not asked(parts)


@pytest.mark.parametrize(
    ("status", "mime", "received", "url", "kind"),
    [
        (200, "application/pdf", b"", PAGE, "pdf"),
        (200, "application/octet-stream", b"%PDF-1.4", PAGE, "pdf"),
        (200, "application/zip", b"PK\x03\x04", PAGE + ".docx", "office"),
        (200, "text/html", b"<html>", PAGE, None),
        (200, "image/png", b"\x89PNG\r\n\x1a\n\x00", PAGE, None),
        (200, 'text/html; name="pdf-viewer.html"', b"<html>", PAGE, None),
        (200, 'text/html; profile="https://example.invalid/pdf"', b"<html>", PAGE, None),
        (200, "application/x-pdf-viewer+html", b"<html>", PAGE, None),
        (200, "Application/PDF; name=x.html", b"", PAGE, "pdf"),
        (200, "text/html", b"%PDF-1.4", PAGE, "pdf"),  # the signature alone is enough
        (203, "application/pdf", b"", PAGE, "pdf"),
        (206, "application/pdf", b"%PDF-1.4", PAGE, "pdf"),
        (206, "", b"%PDF-1.4", PAGE, "pdf"),
        (201, "application/x-pdf", b"", PAGE, "pdf"),
        (204, "application/pdf", b"%PDF-1.4", PAGE, None),
        (205, "application/pdf", b"%PDF-1.4", PAGE, None),
        (302, "application/pdf", b"%PDF-1.4", PAGE, None),
        (404, "application/pdf", b"%PDF-1.4", PAGE, None),
    ],
)
def test_cut_document_reads_only_a_successful_body(
    status: int, mime: str, received: bytes, url: str, kind: str | None
) -> None:
    resp = Response()
    resp.status_code, resp.url, resp.headers = status, url, Headers({"content-type": mime})
    # A raw download keeps its bytes outside the response buffer.
    assert (
        cut_document(CurlTimeout("cut", CurlECode.OPERATION_TIMEDOUT, resp), received, PAGE) == kind
    )
    assert cut_document(CurlError("reset", CurlECode.RECV_ERROR), b"%PDF-1.4", PAGE) is None


OFFICE_MEDIA = [
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel.sheet.macroEnabled.12",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
    "application/rtf",
    "text/rtf",
    "application/epub+zip",
]


@pytest.mark.parametrize("mime", OFFICE_MEDIA)
def test_a_cut_office_type_is_named_as_a_whole_reply_names_it(mime: str) -> None:
    # The strict media type check loses no real Office type that body_kind accepts.
    assert judge.body_kind(mime, b"", PAGE) == "office"
    assert judge.media_kind(mime) == "office"
    assert judge.media_kind(mime + '; name="x.html"') == "office"
    resp = Response()
    resp.status_code, resp.url, resp.headers = 200, PAGE, Headers({"content-type": mime})
    timeout = CurlTimeout("cut", CurlECode.OPERATION_TIMEDOUT, resp)
    assert cut_document(timeout, b"", PAGE) == "office"


# Registered aliases (shared-mime-info) of a document type that a whole reply's
# body_kind already names a document (C7 B1).
ALIASES = {"image/pdf": "pdf", "application/nappdf": "pdf", "application/x-msword": "office"}
NOT_ALIASES = [
    "image/pdfx",
    "image/pdf+xml",
    "x-image/pdf",
    "application/nappdf2",
    "application/x-msword-viewer",
    'text/html; name="image/pdf"',
    "text/html; type=application/x-msword",
    "text/html; charset=application/nappdf",
]


def timed_out(status: int, mime: str) -> CurlTimeout:
    resp = Response()
    resp.status_code, resp.url, resp.headers = status, PAGE, Headers({"content-type": mime})
    return CurlTimeout("cut", CurlECode.OPERATION_TIMEDOUT, resp)


# Not a registered alias: an exact compatibility value that a whole reply already
# names a document and that a cut reply named before C7 B1.
COMPATIBLE = {"text/pdf": "pdf"}
NOT_COMPATIBLE = [
    "text/pdfx",
    "text/pdf+xml",
    "text/x-pdf",
    "x-text/pdf",
    "text/pdf-viewer",
    "text/pd",
    "text /pdf",
    'text/html; name="text/pdf"',
    "text/html; charset=text/pdf",
    "text/html; type=text/pdf",
]


@pytest.mark.parametrize("mime", [*ALIASES, *COMPATIBLE])
def test_an_exact_alias_names_a_cut_document_as_a_whole_reply_does(mime: str) -> None:
    kind = (ALIASES | COMPATIBLE)[mime]
    assert judge.body_kind(mime, b"", PAGE) == kind
    assert judge.media_kind(mime) == kind
    assert judge.media_kind(f" {mime.upper()} ; charset=binary") == kind
    # The type alone, with no bytes at all, names it.
    assert cut_document(timed_out(200, mime), b"", PAGE) == kind
    assert cut_document(timed_out(206, mime), b"", PAGE) == kind
    assert cut_document(timed_out(302, mime), b"", PAGE) is None


@pytest.mark.parametrize("mime", [*NOT_ALIASES, *NOT_COMPATIBLE])
def test_an_alias_inside_another_type_or_a_parameter_names_nothing(mime: str) -> None:
    assert judge.media_kind(mime) is None
    assert cut_document(timed_out(200, mime), b"<html>", PAGE) is None
    # The signature is still read on its own.
    assert cut_document(timed_out(200, mime), b"%PDF-1.7", PAGE) == "pdf"


@pytest.mark.parametrize(
    ("head", "url", "kind"),
    [
        (b"%PDF-1.7", PAGE, "pdf"),
        (b"\n %PDF-1.7", PAGE, "pdf"),
        (b"{\\rtf1", PAGE, "office"),
        (b"PK\x03\x04", PAGE + ".xlsx", "office"),
        (b"\xd0\xcf\x11\xe0", PAGE + ".doc", "office"),
        (b"PK\x03\x04", PAGE, None),
        (b"<html>", PAGE + ".pdf", None),
        (b"", PAGE, None),
    ],
)
def test_a_document_signature_needs_no_type(head: bytes, url: str, kind: str | None) -> None:
    assert judge.signature_kind(head, url) == kind


# ------------------------------- other consumers of a cut document reply (C7 B3)

NAMED = PAGE + ".pdf"
PRODUCT = "https://www.amazon.co.uk/dp/B000000001"
NONE_ELSE = dict(h=1, b=0, s=0, v=0, p=0, docling=0, fallback=0)


def reason_for(late: bool) -> str:
    return "document deadline" if late else "document timeout"


def steps(result: chains.ChainResult) -> list[tuple[str, str, str, str]]:
    return [(a.step, a.engine, a.outcome, a.reason) for a in result.attempts]


@pytest.mark.parametrize("late", [True, False])
def test_a_cut_named_download_ends_before_a_backup_engine(
    monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    # Two HTTP engines fetch a named document's bytes. The first one's transfer
    # names the PDF, then runs out: the second is never paced, asked or parsed.
    # At the deadline itself the request's own limit cancels the transfer first,
    # as before, and the fetch leaves no row.
    seen = cut_transfer(monkeypatch, 200, "application/pdf", b"", late=late)
    pacer = Pacer(0)
    parts = stack(
        http=Wire("h"), vpn=FakeFetcher("v", reply=replace(PDF, final_url=NAMED)), pacer=pacer
    )
    plan = parts.runner.chains.steps
    plan["http"] = replace(plan["http"], engines=("h", "v"))
    result = run(parts, NAMED)
    reason = reason_for(late)
    assert result.status == "error" and result.warnings[-1] == reason
    assert steps(result) == ([] if late else [("http", "h", "error", reason)])
    assert parts.calls() == NONE_ELSE and pacer.waits == 1 and len(seen) == 1
    assert not asked(parts)


@pytest.mark.parametrize("mime", [*ALIASES, 'text/html; name="image/pdf"'])
def test_a_named_download_cut_on_an_alias_ends_before_a_backup_engine(
    monkeypatch: pytest.MonkeyPatch, mime: str
) -> None:
    # An alias alone names the document, with no bytes. A page type that only
    # carries the alias in a parameter is no evidence: the backup engine reads it.
    cut_transfer(monkeypatch, 200, mime, b"", late=False)
    parts = stack(http=Wire("h"), vpn=FakeFetcher("v", reply=replace(PDF, final_url=NAMED)))
    plan = parts.runner.chains.steps
    plan["http"] = replace(plan["http"], engines=("h", "v"))
    result = run(parts, NAMED)
    if mime in ALIASES:
        assert result.status == "error"
        assert result.warnings == ["http: error (document timeout)", "document timeout"]
        assert steps(result) == [("http", "h", "error", "document timeout")]
        assert parts.calls() == NONE_ELSE
    else:
        assert result.status == "ok" and result.engine_id == "docling"
        assert parts.calls() == NONE_ELSE | dict(v=1, docling=1)
        no_document_reason(result)
    assert not asked(parts)


def test_a_cut_product_page_ends_the_route_and_the_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    # The product route's own page fetch names a PDF, then runs out before the
    # route's limit: no stealth step, no guard and no paid step follow.
    cut_transfer(monkeypatch, 200, "application/pdf", b"", late=False)
    parts = stack(http=Wire("h"))
    parts.runner.routes = {AmazonRoute.name: AmazonRoute()}
    result = run(parts, PRODUCT)
    assert result.status == "error" and result.warnings == ["document timeout"]
    assert result.step == "route:amazon-variants"
    assert steps(result) == [("route:amazon-variants", "h", "error", "document timeout")]
    assert parts.calls() == NONE_ELSE and not asked(parts)


def transfers(
    monkeypatch: pytest.MonkeyPatch, *plan: tuple[int, str, bytes, bool]
) -> list[list[object]]:
    """curl's transfers in order, one plan entry each, the last one repeated:
    (status, type, bytes, whole). A whole reply answers at once. Any other runs to
    its transfer timeout and times out with those headers and bytes. Returns
    [timeout, outcome, start time] per transfer."""
    log: list[list[object]] = []

    async def request(self: object, method: str, **kw: object) -> Response:
        timeout = kw["timeout"]
        assert isinstance(timeout, float)
        entry: list[object] = [timeout, "started", time.monotonic()]
        log.append(entry)
        status, mime, body, whole = plan[min(len(log), len(plan)) - 1]
        resp = Response()
        resp.status_code = status
        resp.url = str(kw.get("url") or PAGE)
        resp.headers = Headers({"content-type": mime} if mime else {})
        resp.content = body
        if whole:
            entry[1] = "whole"
            return resp
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            entry[1] = "cancelled"
            raise
        entry[1] = "timed out"
        raise CurlTimeout("Operation timed out", CurlECode.OPERATION_TIMEDOUT, resp)

    monkeypatch.setattr(static.AsyncCurlSession, "request", request)
    return log


SECOND = {
    "a whole pdf": (200, "application/pdf", b"%PDF-1.7 whole", True),
    "a whole page": (200, "text/html", ARTICLE.encode(), True),
}


def product_stack(pacing: float = 0.0) -> Stack:
    parts = stack(http=Wire("h"), pacer=Pacer(pacing))
    parts.runner.routes = {AmazonRoute.name: AmazonRoute()}
    return parts


@pytest.mark.parametrize("pacing", [0.0, BUDGET * 0.2])
@pytest.mark.parametrize("second", list(SECOND))
@pytest.mark.parametrize("evidence", ["headers alone", "magic alone", "alias image/pdf alone"])
def test_a_product_fetch_cut_at_the_route_limit_ends_on_its_own_evidence(
    monkeypatch: pytest.MonkeyPatch, evidence: str, second: str, pacing: float
) -> None:
    # The route's own page transfer runs to the route's limit. It ends on its own
    # timeout inside the limit's grace, so its headers or first bytes still name the
    # PDF and the request ends there. A second transfer, which would answer
    # differently, never starts: no parser, stealth, guard or paid step.
    log = transfers(monkeypatch, (*EVIDENCE[evidence], False), SECOND[second])
    parts = product_stack(pacing)
    started = time.monotonic()
    result = run(parts, PRODUCT)
    assert result.status == "error" and result.warnings == ["document deadline"]
    assert steps(result) == [("route:amazon-variants", "h", "error", "document deadline")]
    assert parts.calls() == NONE_ELSE and not asked(parts)
    assert [entry[1] for entry in log] == ["timed out"]
    # The transfer's own timeout, set after pacing, ends past the route's limit and
    # inside the first half of its grace. It is never longer than the step timeout.
    timeout, _, begun = log[0]
    assert isinstance(timeout, float) and isinstance(begun, float)
    assert timeout <= min(BUDGET, BUDGET - pacing + PAGE_GRACE_S / 2)
    assert begun + timeout - started >= BUDGET


NO_EVIDENCE = {
    "no response": (0, "", b""),
    "html": (200, "text/html", b"<html><p>cut"),
    "html naming an alias": (200, 'text/html; name="image/pdf"', b"<html><p>cut"),
}


@pytest.mark.parametrize("first", list(NO_EVIDENCE))
def test_a_product_fetch_without_evidence_at_the_route_limit_recovers_as_before(
    monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    # Nothing by the route's limit names a document: still the route's own timeout,
    # and the chain's http step reads the page as before. Only the first transfer's
    # end differs from b96b1e8: its own timeout, not a cancel.
    log = transfers(monkeypatch, (*NO_EVIDENCE[first], False), SECOND["a whole page"])
    parts = product_stack()
    result = run(parts, PRODUCT)
    assert result.status == "ok" and result.step == "http"
    assert steps(result)[0] == ("route:amazon-variants", "h", "error", "TimeoutError")
    assert [entry[1] for entry in log][:2] == ["timed out", "whole"]
    assert parts.calls()["h"] >= 2 and parts.calls() | dict(h=1) == NONE_ELSE
    assert not asked(parts)
    no_document_reason(result)


def test_a_caller_cancel_inside_the_route_limit_grace_stops_the_transfer_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The route's limit has passed and its transfer has its grace. The caller's own
    # limit then ends the request: the transfer is cancelled, not waited for.
    # A long grace, and pacing first: the limit expires at BUDGET, the caller's
    # limit 0.15 s later, the transfer's own timeout 0.5 s after the limit.
    monkeypatch.setattr(routes_base, "PAGE_GRACE_S", 1.0)
    log = transfers(monkeypatch, (200, "application/pdf", b"", False))
    parts = product_stack(BUDGET * 0.5)
    attempts: list[chains.Attempt] = []

    async def cancelled() -> None:
        async with asyncio.timeout(BUDGET + 0.15):
            await parts.runner.run(PRODUCT, BUDGET, attempts)

    with pytest.raises(TimeoutError):
        asyncio.run(cancelled())
    assert [entry[1] for entry in log] == ["cancelled"]
    assert attempts == [] and parts.calls() == NONE_ELSE and not asked(parts)


class Stuck(Wire):
    """Its first transfer ignores every timeout; later ones go through curl."""

    cancelled = False

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        if self.calls:
            return await super().fetch(url, opts)
        self.calls.append(url)
        self.opts.append(opts)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("not cancelled")


def test_a_product_fetch_that_ignores_its_timeout_gets_only_the_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The grace is bounded: a transfer that never ends on its own is cancelled
    # with the route, which ends on its timeout, and the chain reads the page.
    transfers(monkeypatch, SECOND["a whole page"])
    parts = stack(http=Stuck("h"))
    parts.runner.routes = {AmazonRoute.name: AmazonRoute()}
    result = run(parts, PRODUCT)
    assert result.status == "ok" and result.step == "http"
    assert steps(result)[0] == ("route:amazon-variants", "h", "error", "TimeoutError")
    assert isinstance(parts.http, Stuck) and parts.http.cancelled
    assert result.attempts[0].wall_s < BUDGET + PAGE_GRACE_S * 2


@pytest.mark.parametrize("url", [NAMED, PRODUCT])
def test_cancellation_during_a_named_or_route_document_transfer(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    cut_transfer(monkeypatch, 200, "application/pdf", b"")
    parts = stack(http=Wire("h"))
    parts.runner.routes = {AmazonRoute.name: AmazonRoute()}
    attempts: list[chains.Attempt] = []

    async def cancelled() -> None:
        async with asyncio.timeout(0.1):
            await parts.runner.run(url, BUDGET, attempts)

    with pytest.raises(TimeoutError):
        asyncio.run(cancelled())
    assert attempts == [] and parts.calls() == NONE_ELSE and not asked(parts)


class Enriching:
    """A route that fails, then would add details to any page the chain found."""

    name = AmazonRoute.name
    needs = frozenset({"fetcher"})

    def __init__(self) -> None:
        self.enriched = 0

    def target(self, url: str) -> str | None:
        return url

    async def run(self, ctx: object) -> RouteResult:
        return RouteResult("blocked", "h", reason="blocked", tried=frozenset({"http"}))

    async def enrich(self, ctx: object, html: str, final_url: str) -> RouteResult | None:
        self.enriched += 1
        return RouteResult("ok", "h", markdown="## Extra")


def test_a_partial_page_before_a_cut_document_is_kept_without_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cut_transfer(monkeypatch, 200, "application/pdf", b"%PDF-1.7")
    site = {"match": "example.invalid/article", "route": AmazonRoute.name}
    site["chain"] = ["http", "stealth", "vpn", "paid"]
    parts = stack(
        stealth=FakeBrowser("s", reply=EngineReply("ok", 200, PAGE, "text/html", html=SHORT)),
        vpn=Wire("v"),
        site=site,
    )
    route = Enriching()
    parts.runner.routes = {route.name: route}
    result = run(parts)
    assert result.status == "partial" and result.step == "stealth"
    assert "Hello there" in result.markdown and "Extra" not in result.markdown
    assert result.warnings[-1] == "document deadline" and route.enriched == 0
    assert parts.calls() == dict(h=0, b=0, s=1, v=1, p=0, docling=0, fallback=0)
    assert not asked(parts)
