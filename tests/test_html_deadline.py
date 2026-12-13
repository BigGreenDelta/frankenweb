"""The document deadline applies to document reads, never to an ordinary page.

An extensionless URL is an ordinary page until its reply says otherwise. Its HTTP
and VPN steps, pacing included, keep the step timeout and fall through as before.
Once a reply turns out a document, the time already spent counts against the one
request deadline, so a late discovery ends before any parser starts, with no second
download and no other reader.
"""

import asyncio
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
from frankenweb.routes.amazon import AmazonRoute
from frankenweb.routes.base import RouteResult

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
}


@pytest.mark.parametrize("via", ["http", "vpn"])
@pytest.mark.parametrize("evidence", list(EVIDENCE))
def test_a_timed_out_document_reply_stops_the_chain(
    monkeypatch: pytest.MonkeyPatch, via: str, evidence: str
) -> None:
    seen = cut_transfer(monkeypatch, *EVIDENCE[evidence])
    parts = transport(via)
    result = run(parts)
    assert result.status == "error" and result.warnings == ["document deadline"]
    last = result.attempts[-1]
    assert (last.step, last.outcome, last.reason) == (via, "error", "document deadline")
    # Identified: no parser, no other reader, no retry, no paid step, no guard.
    assert parts.calls() == reached(via) and seen == [BUDGET]
    assert not asked(parts)


@pytest.mark.parametrize("via", ["http", "vpn"])
def test_a_document_cut_before_the_deadline_is_still_final(
    monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    # A transport that stops early leaves budget, but the document is identified.
    cut_transfer(monkeypatch, 200, "application/pdf", b"", late=False)
    parts = transport(via)
    result = run(parts)
    assert result.status == "error" and result.warnings == ["document timeout"]
    assert result.attempts[-1].reason == "document timeout"
    assert parts.calls() == reached(via) and not asked(parts)


GENERIC = {
    "html": (200, "text/html", b"<html><body>cut"),
    "no response": (0, "", b""),
    "pdf behind a redirect": (302, "application/pdf", b"%PDF-1.7"),
    "pdf error page": (500, "application/pdf", b"%PDF-1.7"),
    "pdf with no content": (204, "application/pdf", b""),
    "html naming a pdf file": (200, 'text/html; name="pdf-viewer.html"', b"<html>cut"),
    "html with a pdf profile": (200, 'text/html; profile="https://example.invalid/pdf"', b"<html>"),
    "a type that only mentions pdf": (200, "application/x-pdf-viewer+html", b"<html>"),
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
    assert [(a.outcome, a.reason) for a in cut] == [("error", "failed")]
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
    assert [(a.step, a.reason) for a in result.attempts] == [("http", "failed"), ("browser", "")]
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
    assert result.status == "error" and result.warnings == [reason]
    assert steps(result) == ([] if late else [("http", "h", "error", reason)])
    assert parts.calls() == NONE_ELSE and pacer.waits == 1 and len(seen) == 1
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


def test_a_product_fetch_cut_at_the_route_limit_is_read_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A transfer that runs to the route's own limit is cancelled by it, so its
    # headers are never read. The chain's http step fetches once more; that cut
    # names the PDF and ends the request with no stealth, guard or paid step.
    cut_transfer(monkeypatch, 200, "application/pdf", b"")
    parts = stack(http=Wire("h"))
    parts.runner.routes = {AmazonRoute.name: AmazonRoute()}
    result = run(parts, PRODUCT)
    assert result.status == "error" and result.warnings == ["document deadline"]
    assert steps(result) == [
        ("route:amazon-variants", "h", "error", "TimeoutError"),
        ("http", "h", "error", "document deadline"),
    ]
    assert parts.calls() == NONE_ELSE | dict(h=2) and not asked(parts)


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
