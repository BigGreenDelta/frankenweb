"""The document deadline applies to document reads, never to an ordinary page.

An extensionless URL is an ordinary page until its reply says otherwise. Its HTTP
and VPN steps, pacing included, keep the step timeout and fall through as before.
Once a reply turns out a document, the time already spent counts against the one
request deadline, so a late discovery ends before any parser starts, with no second
download and no other reader.
"""

import asyncio
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest
from test_chains import ARTICLE, CONV, MAIN, AllowAll

from frankenweb import chains
from frankenweb.engines.base import EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser, FakeDocParser, FakeFetcher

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
) -> Stack:
    data = tomllib.loads((ROOT / "chains.toml").read_text())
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


def run(parts: Stack) -> chains.ChainResult:
    async def bounded() -> chains.ChainResult:
        async with asyncio.timeout(10):
            return await parts.runner.run(PAGE, BUDGET)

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
