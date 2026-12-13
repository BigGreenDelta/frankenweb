"""The chain and judge against the corpus: step names, and every offline fixture replayed.

Each case with a fixture is replayed through the repo chains.toml, with the recorded
answer as the http step and fakes for the other steps. The replay runs with the
default deny-all guard, so the paid fake never runs there; that is the guard's
work, not the chain's. test_paid_runs_only_when_no_free_step_returned_the_page
replays every case once more with a guard that says yes.
"""

import asyncio
import copy
import gzip
import json
import tomllib
from pathlib import Path

import pytest

from frankenweb import chains
from frankenweb.engines.base import EngineContext, EngineReply, FetchOpts
from frankenweb.engines.fakes import FakeBrowser, FakeDocParser, FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent

REPO = Path(__file__).resolve().parents[1]
CORPUS = tomllib.loads((REPO / "corpus" / "corpus.toml").read_text())
BASE = tomllib.loads((REPO / "chains.toml").read_text())
FIXTURES = REPO / "corpus" / "fixtures"
CASES = {c["id"]: c for c in CORPUS["case"]}
REPLAYED = sorted(i for i in CASES if (FIXTURES / i / "manifest.json").is_file())
MAIN = MainContent(EngineContext("trafilatura", "2.4.0"))
CONV = Converter(EngineContext("html-to-markdown", "4.0.3"))


def corpus_steps() -> set[str]:
    names: set[str] = set()
    for case in CORPUS["case"]:
        exp = case.get("expect", {})
        names |= {w for w in exp.get("winners", []) if not w.startswith("route:")}
        names |= set(exp.get("forbid_steps", []))
    return names


def test_every_corpus_step_is_a_chain_step_and_back():
    steps = set(BASE["steps"])
    assert corpus_steps() == steps == set(chains.STEP_NAMES)
    in_chains = {s for c in BASE["chain"].values() for s in c["steps"]}
    assert in_chains == steps


class Replay(FakeFetcher):
    """Serves the recorded exchange for its URL, the way the http engine maps statuses."""

    def __init__(self, case_id: str) -> None:
        manifest = json.loads((FIXTURES / case_id / "manifest.json").read_text())
        self.exchanges = {e["url"]: e for e in manifest["exchanges"]}
        self.case_id = case_id
        super().__init__("http-replay")

    async def fetch(self, url: str, opts: FetchOpts) -> EngineReply:
        self.calls.append(url)
        ex = self.exchanges[url]
        body = (FIXTURES / self.case_id / ex["body"]).read_bytes()
        if ex.get("stored") == "gzip":
            body = gzip.decompress(body)
        ctype = ex["headers"].get("content-type", "")
        status = ex["status"]
        final = ex.get("final_url") or url
        if ctype and not ctype.startswith(("text/", "application/xhtml", "application/xml")):
            return EngineReply("ok" if status < 400 else "failed", status, final, ctype, raw=body)
        if status in (404, 410):
            st = "not_found"
        elif status in (401, 403, 429, 503):
            st = "blocked"
        elif status >= 400:
            st = "failed"
        else:
            st = "ok"
        return EngineReply(
            st, status, final, ctype or "text/html", html=body.decode("utf-8", "replace")
        )


def replay(case_id: str, guard: chains.Guard | None = None):
    http = Replay(case_id)
    browser = FakeBrowser("fake-browser")
    stealth = FakeBrowser("fake-stealth")
    docs = FakeDocParser("fake-docs", markdown="# Parsed document\n\nreal text")
    paid = FakeFetcher(
        "fake-paid",
        reply=lambda u: EngineReply("ok", 200, u, "text/html", html="<p>paid</p>" * 200),
    )
    d = copy.deepcopy(BASE)
    d["steps"].update(
        http=["http-replay"],
        browser=["fake-browser"],
        stealth=["fake-stealth"],
        docs=["fake-docs"],
        paid=["fake-paid"],
    )
    c = chains.parse(d)
    engines = {e.id: chains.Slot(e, "free") for e in (http, browser, stealth, docs)}
    engines["fake-paid"] = chains.Slot(paid, "paid")
    res = asyncio.run(
        chains.Runner(c, engines, MAIN, guard, env={}, converter=CONV).run(CASES[case_id]["url"], 5)
    )
    return res, {"http": http, "browser": browser, "stealth": stealth, "docs": docs, "paid": paid}


@pytest.mark.parametrize("case_id", REPLAYED)
def test_replayed_case(case_id):
    case = CASES[case_id]
    exp = case["expect"]
    res, fakes = replay(case_id)
    ran = {a.step for a in res.attempts if a.outcome != "skipped"}
    body = f"{res.title}\n{res.markdown}"

    assert fakes["paid"].calls == [], "the paid step must never run in the corpus"
    for step in exp.get("forbid_steps", []):
        assert step not in ran, f"{step} ran: {res.tiers_tried}"
    for text in exp.get("must_not_contain", []):
        assert text not in body
    winners = [w for w in exp.get("winners", []) if not w.startswith("route:")]
    replay_mode = case["fixture"]["replay"]
    if replay_mode == "route-data" or (not winners and exp.get("winners")):
        # A site route (S2.2) reads this data live; only the negatives apply here.
        return
    if replay_mode == "shell":
        # Only the first answer: the judge must escalate, never accept it.
        first = res.attempts[0]
        assert first.step == "http" and first.outcome != "ok", res.tiers_tried
        if winners:
            assert "browser" in ran
        else:
            assert res.status in exp["status"]
        return
    assert res.status in exp["status"], (res.status, res.tiers_tried, res.warnings)
    if winners:
        assert res.step in winners, res.tiers_tried
    if res.status == "ok" and res.step != "docs":  # the docs fake parses nothing
        for text in exp.get("must_contain", []):
            assert text in body, text
        assert len(res.markdown) >= exp.get("min_chars", 0)


def test_docs_case_keeps_the_fragment_path_b2():
    res, _ = replay("python-docs-asyncio-task")
    links = [part.split(")")[0] for part in res.markdown.split("](")[1:]]
    assert links and not [h for h in links if h.startswith("#")]
    # A bare href="#asyncio.create_task" in the page; trafilatura 2.4 drops the sidebar
    # table of contents (#coroutines and the like), which is boilerplate.
    assert "https://docs.python.org/3/library/asyncio-task.html#asyncio.create_task" in links
    assert "https://docs.python.org/3/glossary.html#term-coroutine" in links
    assert not [h for h in links if h.startswith("https://docs.python.org#")]


def test_docx_fixture_is_parsed_never_read_as_text_b1():
    res, fakes = replay("govuk-docx")
    assert res.status == "ok" and res.step == "docs"
    assert fakes["docs"].seen and fakes["docs"].seen[0][0] > 60_000
    assert "PK" not in res.markdown and fakes["browser"].calls == []


class Recording:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        self.asked.append(req.engine_id)
        return chains.Decision(True)

    async def spent(self, req: chains.GuardRequest, credits: float | None) -> None:
        return None


@pytest.mark.parametrize("case_id", REPLAYED)
def test_replayed_case_on_the_shipped_chains(case_id):
    """The repo chains.toml as it deploys: only the http step has an engine (the replay)."""
    case = CASES[case_id]
    exp = case["expect"]
    d = copy.deepcopy(BASE)
    d["steps"]["http"] = "http-replay"
    guard = Recording()
    runner = chains.Runner(
        chains.parse(d),
        {"http-replay": chains.Slot(Replay(case_id), "free")},
        MAIN,
        guard,
        env={},
        converter=CONV,
    )
    res = asyncio.run(runner.run(case["url"], 5))
    assert guard.asked == []
    mode = case["fixture"]["replay"]
    if mode == "shell":
        assert res.status != "ok", res.tiers_tried
    if case["kind"] in ("pdf", "docx", "arxiv-pdf"):
        assert res.status == "error" and "no document reader" in res.warnings[-1]
        assert not res.markdown
    if mode == "full" and exp.get("winners") == ["http"]:
        assert res.status in exp["status"] and res.step == "http", res.tiers_tried


def test_visible_text_matches_lxml_on_every_fixture():
    """The judge's thresholds were tuned on lxml's text_content(); the stdlib count must match."""
    import lxml.html

    from frankenweb import judge

    def lxml_counts(html: str) -> tuple[int, int | None]:
        tree = lxml.html.fromstring(html)
        for n in tree.xpath("//script|//style|//noscript|//template|//svg"):
            n.drop_tree()
        bodies = tree.xpath("//body")
        body = len(" ".join(bodies[0].text_content().split())) if bodies else None
        return len(" ".join(tree.text_content().split())), body

    checked = 0
    for case_id in REPLAYED:
        if CASES[case_id]["fixture"]["replay"] == "route-data" and case_id.startswith("reddit"):
            continue  # the recorded request is the data API, not the case URL
        reply = asyncio.run(Replay(case_id).fetch(CASES[case_id]["url"], FetchOpts()))
        if "html" not in reply.content_type or not reply.html.strip():
            continue
        assert judge.visible_text(reply.html) == lxml_counts(reply.html), case_id
        checked += 1
    assert checked >= 15


@pytest.mark.parametrize("case_id", REPLAYED)
def test_paid_runs_only_when_no_free_step_returned_the_page(case_id):
    """With a guard that says yes, the paid step runs last, after the guard is asked,
    and only when no free step returned an ok page or a browser loaded one."""
    guard = Recording()
    res, fakes = replay(case_id, guard)
    paid = [a for a in res.attempts if a.step == "paid" and a.outcome != "skipped"]
    if not fakes["paid"].calls:
        assert not paid and guard.asked == []
        return
    assert guard.asked == ["fake-paid"] and len(fakes["paid"].calls) == 1
    assert res.attempts[-1].step == "paid", res.tiers_tried
    before = res.attempts[:-1]
    assert not [a for a in before if a.outcome == "ok"], res.tiers_tried
    assert not [a for a in before if a.step in ("browser", "stealth") and a.outcome == "shell"]


def test_a_shell_with_no_rendering_step_is_partial_and_says_so_d2():
    """FETCH_TIERS=http: the http shell is kept as partial; the warning names no browser."""
    case = CASES["thingiverse-benchy"]
    d = copy.deepcopy(BASE)
    d["steps"]["http"] = "http-replay"
    c = chains.apply_env(chains.parse(d), {"FETCH_TIERS": "http"})
    assert c.plan(case["url"])[0].steps == ("http",)
    engines = {"http-replay": chains.Slot(Replay("thingiverse-benchy"), "free")}
    res = asyncio.run(chains.Runner(c, engines, MAIN, env={}, converter=CONV).run(case["url"], 5))
    assert res.status == "partial" and res.step == "http"
    assert res.warnings[-1].startswith("Incomplete page: ")
    assert res.warnings[-1].endswith("; this chain has no step that renders pages")
    assert "browser" not in res.warnings[-1]


APP_SHELL = (REPO / "tests" / "fixtures" / "app-shell.html").read_text()
SHOP_URL = "https://shop.test/"


def shipped(http: FakeFetcher) -> chains.Runner:
    """The repo chains.toml as it deploys: only the http step has an engine."""
    d = copy.deepcopy(BASE)
    d["steps"]["http"] = http.id
    return chains.Runner(
        chains.parse(d), {http.id: chains.Slot(http, "free")}, MAIN, env={}, converter=CONV
    )


def test_example_com_is_ok_on_the_shipped_chains():
    """Item 459: a short, complete static page is ok, with a short-page warning."""
    res = asyncio.run(shipped(Replay("example-domain")).run("https://example.com/", 5))
    assert res.status == "ok" and res.step == "http", res.tiers_tried
    assert res.tiers_tried[0] == "http: thin (thin page (156 chars))"
    assert res.warnings == ["short page: no step returned more than this"]
    assert "Example Domain" in f"{res.title}\n{res.markdown}"
    # With browser, stealth and paid fakes in the chain it is still the http page, ok.
    res, fakes = replay("example-domain", Recording())
    assert res.status == "ok" and res.step == "http", res.tiers_tried
    assert fakes["paid"].calls == []  # the browser fakes fail, so stealth does run


def test_a_short_app_shell_stays_partial_without_a_browser():
    http = FakeFetcher(
        "shell-http", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=APP_SHELL)
    )
    res = asyncio.run(shipped(http).run(SHOP_URL, 5))
    assert res.status == "partial" and res.step == "http", res.tiers_tried
    assert res.tiers_tried[0] == "http: shell (script app (0 chars shown in <body>, 2 scripts))"
    assert res.warnings[-1].startswith("Incomplete page: script app")
    assert res.warnings[-1].endswith("; this chain has no step that renders pages")


def test_a_short_app_shell_gets_a_browser():
    d = copy.deepcopy(BASE)
    d["steps"].update(http=["shell-http"], browser=["fake-browser"])
    http = FakeFetcher(
        "shell-http", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=APP_SHELL)
    )
    article = (
        "<html><body><article>" + "<p>Rendered item text.</p>" * 40 + "</article></body></html>"
    )
    browser = FakeBrowser(
        "fake-browser", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=article)
    )
    engines = {e.id: chains.Slot(e, "free") for e in (http, browser)}
    res = asyncio.run(
        chains.Runner(chains.parse(d), engines, MAIN, env={}, converter=CONV).run(SHOP_URL, 5)
    )
    assert browser.calls == [SHOP_URL]
    assert res.status == "ok" and res.step == "browser", res.tiers_tried


def test_a_short_render_after_a_shell_stays_partial():
    """The browser rendered before the content came: short, but not known to be whole."""
    d = copy.deepcopy(BASE)
    d["steps"].update(http=["shell-http"], browser=["fake-browser"])
    http = FakeFetcher(
        "shell-http", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=APP_SHELL)
    )
    early = "<html><body><h1>Shop</h1><p>" + "Welcome to the shop. " * 8 + "</p></body></html>"
    browser = FakeBrowser(
        "fake-browser", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=early)
    )
    engines = {e.id: chains.Slot(e, "free") for e in (http, browser)}
    res = asyncio.run(
        chains.Runner(chains.parse(d), engines, MAIN, env={}, converter=CONV).run(SHOP_URL, 5)
    )
    assert browser.calls == [SHOP_URL] and res.tiers_tried[1].startswith("browser: thin")
    assert res.status == "partial" and res.step == "browser", res.tiers_tried
    assert res.warnings[-1] == "short page: no step returned more than this"


SCRIPT_APP_PAGES = REPO / "tests" / "fixtures" / "script-app"


def fixture_fetcher(key: str) -> FakeFetcher:
    html = (SCRIPT_APP_PAGES / f"{key}.html").read_text()
    return FakeFetcher(
        "fixture-http", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=html)
    )


@pytest.mark.parametrize("key", ["n1", "n2", "n3", "n4", "n5", "n7", "n8"])
def test_common_shells_stay_partial_on_the_shipped_chains(key):
    """Empty mounts among server-rendered chrome: partial, as before PR 17, never ok."""
    res = asyncio.run(shipped(fixture_fetcher(key)).run(SHOP_URL, 5))
    assert res.status == "partial", res.tiers_tried
    assert res.tiers_tried[0].startswith("http: shell (script app (empty mount ")


@pytest.mark.parametrize("before", [True, False])
def test_widget_text_does_not_fill_the_empty_root(before: bool) -> None:
    html = (SCRIPT_APP_PAGES / "n1.html").read_text()
    if before:
        html = html.replace("<body>", "<body><site-header>Store</site-header>")
    else:
        html = html.replace("</body>", "<site-footer>Store</site-footer></body>")
    http = FakeFetcher("h", reply=EngineReply("ok", 200, SHOP_URL, "text/html", html=html))
    res = asyncio.run(shipped(http).run(SHOP_URL, 5))
    assert res.status == "partial" and "empty mount #root" in res.tiers_tried[0]


def test_immediate_meta_redirect_stays_partial_on_the_shipped_chains() -> None:
    res = asyncio.run(shipped(fixture_fetcher("n6")).run(SHOP_URL, 5))
    assert res.status == "partial", res.tiers_tried
    assert res.tiers_tried[0] == "http: shell (meta refresh redirect)"


class AllowAll:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        self.asked.append(req.engine_id)
        return chains.Decision(True)

    async def spent(self, req: chains.GuardRequest, credits: float | None) -> None:
        return None


def http_browser_paid(key: str, rendered: str | None = None):
    """http and browser get the fixture (or the browser gets rendered); a guard says yes."""
    html = (SCRIPT_APP_PAGES / f"{key}.html").read_text()
    d = copy.deepcopy(BASE)
    d["steps"].update(http=["fixture-http"], browser=["fake-browser"], paid=["fake-paid"])
    http = fixture_fetcher(key)
    page = html if rendered is None else rendered
    browser = FakeBrowser(
        "fake-browser", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=page)
    )
    paid = FakeFetcher(
        "fake-paid", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=html)
    )
    engines = {e.id: chains.Slot(e, "free") for e in (http, browser)}
    engines["fake-paid"] = chains.Slot(paid, "paid")
    guard = AllowAll()
    res = asyncio.run(
        chains.Runner(chains.parse(d), engines, MAIN, guard, env={}, converter=CONV).run(
            SHOP_URL, 5
        )
    )
    return res, paid, guard


@pytest.mark.parametrize("key", ["j2", "j3", "j8", "j10"])
def test_a_browser_that_renders_the_same_short_page_keeps_paid_away(key: str) -> None:
    res, paid, guard = http_browser_paid(key)
    readable = key in {"j3", "j8"}
    assert res.attempts[0].outcome == ("thin" if readable else "shell")
    assert paid.calls == [] and guard.asked == []
    assert "paid: skipped (a free step returned the page)" in res.tiers_tried
    assert res.status == ("ok" if readable else "partial") and res.step == "browser"


def test_a_shorter_render_does_not_replace_the_http_shell():
    """The browser did no better than a real empty root: paid gets its go."""
    res, paid, guard = http_browser_paid("n7", rendered="<html><body><p>Hi.</p></body></html>")
    assert guard.asked == ["fake-paid"] and len(paid.calls) == 1
    assert res.tiers_tried[-1].startswith("paid: ") and res.status == "partial"


@pytest.mark.parametrize(
    ("key", "vpn_key", "winner", "status"),
    [
        # Only a render can replace the HTTP fallback at equal length.
        ("n7", None, "http", "partial"),
        ("j3", None, "http", "ok"),
        ("j8", None, "http", "ok"),
        ("j10", None, "http", "partial"),
        # A shorter empty root still signals an incomplete page.
        ("j3", "n7", "http", "partial"),
        # A longer paragraph first seen after a block stays partial.
        ("j13", "j8", "vpn", "partial"),
    ],
)
def test_http_fallback_after_blocked_browser(
    key: str, vpn_key: str | None, winner: str, status: str
) -> None:
    html = (SCRIPT_APP_PAGES / f"{key}.html").read_text()
    static = html.split("<script")[0] + "</body></html>"
    if vpn_key:
        static = (SCRIPT_APP_PAGES / f"{vpn_key}.html").read_text()
    d = copy.deepcopy(BASE)
    d["steps"].update(
        http=["fixture-http"],
        browser=["fake-browser"],
        vpn={"engines": ["vpn-http"], "proxy": "env:VPN", "when": "blocked_seen"},
        paid=["fake-paid"],
    )
    vpn = FakeFetcher(
        "vpn-http", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=static)
    )
    browser = FakeBrowser("fake-browser", reply=EngineReply("blocked", 403, SHOP_URL, "text/html"))
    paid = FakeFetcher(
        "fake-paid", reply=lambda u: EngineReply("ok", 200, u, "text/html", html=static)
    )
    engines = {e.id: chains.Slot(e, "free") for e in (fixture_fetcher(key), browser, vpn)}
    engines["fake-paid"] = chains.Slot(paid, "paid")
    guard = AllowAll()
    runner = chains.Runner(
        chains.parse(d), engines, MAIN, guard, env={"VPN": "http://127.0.0.1:1"}, converter=CONV
    )
    res = asyncio.run(runner.run(SHOP_URL, 5))
    vpn_try = [a for a in res.attempts if a.step == "vpn"]
    assert vpn_try and vpn_try[0].outcome == ("shell" if vpn_key == "n7" else "thin")
    assert res.step == winner and res.status == status, res.tiers_tried
    if key == "n7":
        assert guard.asked == ["fake-paid"] and len(paid.calls) == 1, res.tiers_tried
    else:
        assert guard.asked == [] and paid.calls == []


@pytest.mark.parametrize("key", ["j3", "j8", "j10", "other"])
@pytest.mark.parametrize(
    "mode", ["missing", "error", "failed", "shorter", "tiny", "metered", "full"]
)
def test_inline_code_alone_only_warrants_free_recovery(key: str, mode: str) -> None:
    if key == "other":
        html = (
            "<html><body><p>The office is open weekdays from nine until five. "
            "Visitors can come to the front desk.</p><script>"
            + "track();" * 200
            + "</script></body></html>"
        )
    else:
        html = (SCRIPT_APP_PAGES / f"{key}.html").read_text()
    http = FakeFetcher("h", reply=EngineReply("ok", 200, SHOP_URL, "text/html", html=html))
    rendered = html.replace(".</p>", "</p>")
    if mode == "tiny":
        rendered = "<html><body><p>Hi.</p></body></html>"
    if mode == "full":
        rendered = "<html><body><p>" + "New content. " * 80 + "</p></body></html>"
    browser = FakeBrowser("b", reply=EngineReply("ok", 200, SHOP_URL, "text/html", html=rendered))
    if mode == "error":
        browser.reply = RuntimeError()
    if mode == "failed":
        browser.reply = EngineReply("failed", 500, SHOP_URL)
    paid = FakeFetcher("p")
    d = copy.deepcopy(BASE)
    d["steps"].update(http=["h"], browser=[] if mode == "missing" else ["b"], paid=["p"])
    engines = {
        "h": chains.Slot(http, "free"),
        "b": chains.Slot(browser, "metered" if mode == "metered" else "free"),
        "p": chains.Slot(paid, "paid"),
    }
    guard = AllowAll()
    runner = chains.Runner(chains.parse(d), engines, MAIN, guard, env={}, converter=CONV)
    res = asyncio.run(runner.run(SHOP_URL, 5))
    assert res.attempts[0].outcome == ("shell" if key == "j10" else "thin")
    assert guard.asked == [] and paid.calls == []
    assert browser.calls == ([] if mode in {"missing", "metered"} else [SHOP_URL])
    if mode == "full":
        assert res.step == "browser" and res.status == "ok" and "New content" in res.markdown
    else:
        assert res.step == "http"
        assert res.status == ("partial" if key == "j10" else "ok")
        if key != "j10":
            assert res.markdown.rstrip("\n").endswith(".")
        if mode == "shorter":
            assert res.attempts[1].reason == f"thin page ({len(res.markdown.strip()) - 1} chars)"


@pytest.mark.parametrize("key", ["j3", "j8", "f1", "f2", "g1", "g2", "g3"])
def test_complete_short_pages_are_ok_on_the_shipped_chains(key: str) -> None:
    res = asyncio.run(shipped(fixture_fetcher(key)).run(SHOP_URL, 5))
    assert res.status == "ok" and res.step == "http", res.tiers_tried
    assert res.tiers_tried[0].startswith("http: thin (")
    assert res.warnings == ["short page: no step returned more than this"]
