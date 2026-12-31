import asyncio
import copy
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from frankenweb import chains, judge, routes
from frankenweb.engines.base import EngineContext, EngineReply, Health
from frankenweb.engines.fakes import FakeBrowser, FakeDocParser, FakeFetcher
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.types import Price, ProductFacts
from frankenweb.extraction import Intent

REPO = Path(__file__).resolve().parents[1]
BASE = tomllib.loads((REPO / "chains.toml").read_text())
ARTICLE = (
    "<html><head><title>A</title></head><body><article>"
    + "".join(f"<h2>Part {i}</h2><p>{'word ' * 60}</p>" for i in range(8))
    + "</article></body></html>"
)
MAIN = MainContent(EngineContext("trafilatura", "2.4.0"))
CONV = Converter(EngineContext("html-to-markdown", "4.0.3"))
URL = "https://x.test/p"


def doc(**changes) -> dict:
    d = copy.deepcopy(BASE)
    for k, v in changes.items():
        d[k] = v
    return d


def ok(html: str = ARTICLE, url: str = URL) -> EngineReply:
    return EngineReply("ok", 200, url, "text/html", html=html)


# ---------------------------------------------------------------- config


def test_repo_chains_toml_is_valid_and_names_known_engines():
    from frankenweb import config
    from frankenweb.paths import Paths

    p = Paths(REPO, REPO / "no-local", REPO, REPO, REPO, REPO)
    ids = {s.id for s in config.load(p, use_local=False).specs()}
    c = chains.parse(BASE, engine_ids=ids)
    assert set(c.steps) == set(chains.STEP_NAMES)
    assert c.chains["default"].steps == ("http", "browser", "stealth", "vpn", "paid")
    assert c.chains["documents"] == chains.Chain("documents", ("docs",), 0)
    assert c.steps["vpn"] == chains.Step(
        "vpn", ("scrapling-http",), "env:FETCH_VPN_PROXY", "blocked_seen"
    )
    assert c.main_content == "trafilatura" and c.cache_default_ttl_s == 86400


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"extra": 1}, "unknown key 'extra'"),
        ({"schema": 2}, "schema must be 1"),
        ({"steps": {**BASE["steps"], "turbo": "x"}}, "unknown key 'turbo'"),
        ({"steps": {k: v for k, v in BASE["steps"].items() if k != "docs"}}, "missing: docs"),
        ({"steps": {**BASE["steps"], "http": ""}}, "must not be empty"),
        ({"steps": {**BASE["steps"], "http": 3}}, "an engine id, a list"),
        ({"steps": {**BASE["steps"], "http": [1]}}, "list of non-empty strings"),
        ({"steps": {**BASE["steps"], "vpn": {"engines": [], "proxy": "x"}}}, "proxy must be"),
        ({"steps": {**BASE["steps"], "vpn": {"engines": [], "when": "always"}}}, "when must be"),
        ({"steps": {**BASE["steps"], "vpn": {"engines": [], "speed": 1}}}, "unknown key 'speed'"),
        ({"steps": {**BASE["steps"], "vpn": {"proxy": "env:X"}}}, "engines is required"),
        ({"chain": {"default": {"steps": ["http"], "min_chars": 1}}}, "chain.documents"),
        (
            {"chain": {**BASE["chain"], "default": {"steps": ["http", "turbo"], "min_chars": 1}}},
            "unknown step 'turbo'",
        ),
        (
            {"chain": {**BASE["chain"], "default": {"steps": ["http", "http"], "min_chars": 1}}},
            "named twice",
        ),
        (
            {"chain": {**BASE["chain"], "default": {"steps": ["http"], "min_chars": "400"}}},
            "min_chars must be an integer",
        ),
        (
            {"chain": {**BASE["chain"], "default": {"steps": ["http"], "min_chars": True}}},
            "min_chars must be an integer",
        ),
        ({"chain": {**BASE["chain"], "x": {"steps": ["http"]}}}, "needs steps and min_chars"),
        ({"convert": {"main_content": 1}}, "convert.main_content must be a string"),
        ({"convert": {"extractor": "x"}}, "unknown key 'extractor'"),
        ({"site": [{"chain": ["http"]}]}, "match is required"),
        ({"site": [{"match": "x/*", "chain": ["turbo"]}]}, "unknown step"),
        ({"site": [{"match": "x/*", "routes": "a"}]}, "unknown key 'routes'"),
        ({"site": {"match": "x"}}, "array of tables"),
        ({"cache": {"default_ttl_s": -1}}, "default_ttl_s must be an integer"),
        ({"cache": {"rule": [{"ttl_s": 5}]}}, "needs ttl_s and match"),
        ({"cache": {"rule": [{"ttl_s": 5, "match": "a"}]}}, "list of non-empty strings"),
    ],
)
def test_config_is_strict(change, error):
    with pytest.raises(chains.ChainError, match=error):
        chains.parse(doc(**change))


def test_unknown_engine_ids_are_errors():
    with pytest.raises(chains.ChainError, match="scrapling-http, trafilatura"):
        chains.parse(BASE, engine_ids={"other"})
    site = doc(site=[{"match": "x.test/*", "browser": "ghost"}])
    with pytest.raises(chains.ChainError, match="ghost"):
        chains.parse(site, engine_ids={"scrapling-http", "trafilatura"})


def test_merge_rules():
    before = copy.deepcopy(BASE)
    local = {
        "schema": 99,  # ignored
        "steps": {"browser": "my-browser", "vpn": ["a"]},
        "chain": {"default": {"min_chars": 100}, "news": {"steps": ["http"], "min_chars": 50}},
        "convert": {"converter": "h2m"},
        "site": [{"match": "x.test/*", "chain": ["http", "paid"]}],
        "cache": {"default_ttl_s": 60, "rule": [{"match": ["x.test"], "ttl_s": 1}]},
    }
    base = doc(site=[{"match": "x.test/*", "chain": ["http"]}, {"match": "y.test/*"}])
    c = chains.parse(chains.merge(base, local), has_local=True)
    assert c.has_local
    assert c.steps["browser"].engines == ("my-browser",)
    # A whole step is replaced: the table form's proxy and when are gone.
    assert c.steps["vpn"] == chains.Step("vpn", ("a",))
    assert c.steps["http"].engines == ("scrapling-http",)
    # Key by key within a chain; a new chain is added.
    assert c.chains["default"].min_chars == 100
    assert c.chains["default"].steps == ("http", "browser", "stealth", "vpn", "paid")
    assert c.chains["news"].min_chars == 50
    assert (c.main_content, c.converter) == ("trafilatura", "h2m")
    # Local sites and cache rules go first: the first match wins.
    assert [s.chain for s in c.sites] == [("http", "paid"), ("http",), None]
    site = c.site_for("https://x.test/a")
    assert site is not None and site.chain == ("http", "paid")
    assert c.cache_default_ttl_s == 60
    assert c.cache_rules[0] == chains.CacheRule(1, ("x.test",))
    assert len(c.cache_rules) == len(BASE["cache"]["rule"]) + 1
    # The base document is not changed by a merge.
    assert BASE == before


@pytest.mark.parametrize(
    ("local", "error"),
    [
        ({"engines": {}}, "unknown top-level key 'engines'"),
        ({"steps": "x"}, r"\[steps\] must be a table"),
        ({"chain": {"default": 1}}, r"\[chain.default\] must be a table"),
        ({"site": {"match": "x"}}, "array of tables"),
        ({"cache": {"rule": {"ttl_s": 1}}}, "array of tables"),
    ],
)
def test_merge_is_strict(local, error):
    with pytest.raises(chains.ChainError, match=error):
        chains.merge(BASE, local)


def test_load_reads_local_file_and_env(paths):
    (paths.defaults / "chains.toml").write_text((REPO / "chains.toml").read_text())
    c = chains.load(paths, env={})
    assert not c.has_local
    (paths.local / "chains.local.toml").write_text('[steps]\nbrowser = "b"\n')
    c = chains.load(paths, env={"FETCH_MIN_CHARS": "10"})
    assert c.has_local and c.steps["browser"].engines == ("b",)
    assert c.chains["default"].min_chars == 10
    assert not chains.load(paths, use_local=False, env={}).has_local
    (paths.local / "chains.local.toml").write_text("[steps\n")
    with pytest.raises(chains.ChainError, match="chains.local.toml"):
        chains.load(paths, env={})
    (paths.defaults / "chains.toml").unlink()
    with pytest.raises(chains.ChainError, match="no chains.toml"):
        chains.load(paths, env={})


def test_env_knobs():
    c = chains.parse(BASE)
    t = chains.apply_env(c, {"FETCH_TIERS": "stealth, http,firecrawl,local"})
    assert t.order == ("stealth", "http", "paid", "docs")
    plan, _ = t.plan(URL)
    assert plan.steps == ("stealth", "http", "paid")  # in FETCH_TIERS order
    assert t.plan("https://x.test/a.pdf", document=True)[0].steps == ("docs",)
    assert chains.apply_env(c, {}) == c
    for env, err in (
        ({"FETCH_TIERS": "http,turbo"}, "FETCH_TIERS"),
        ({"FETCH_TIERS": ","}, "FETCH_TIERS names no step"),
        ({"FETCH_TIERS": " , ,"}, "FETCH_TIERS names no step"),
        ({"FETCH_MIN_CHARS": "-5"}, "FETCH_MIN_CHARS"),
        ({"FETCH_MIN_CHARS": "4k"}, "FETCH_MIN_CHARS"),
    ):
        with pytest.raises(chains.ChainError, match=err):
            chains.apply_env(c, env)


def test_plan_picks_site_and_document_chains():
    c = chains.parse(doc(site=[{"match": "*.shop.test/dp/*", "chain": ["http", "paid"]}]))
    assert c.plan("https://www.shop.test/dp/1")[0].steps == ("http", "paid")
    assert c.plan("https://www.shop.test/other")[0].steps == c.chains["default"].steps
    assert c.plan("https://www.shop.test/dp/1", document=True)[0].name == "documents"


def test_absolute_links_fix_b2():
    md = (
        "[a](#part) [b](../glossary.html#term) [c](https://o.test/x) "
        '[d](page_(2).html "t") [e](mailto:a@b.test) ![i](img/p.png) [f](//cdn.test/x)'
    )
    out = chains.absolute_links(md, "https://docs.test/3/library/asyncio.html#old")
    assert "[a](https://docs.test/3/library/asyncio.html#part)" in out
    assert "[b](https://docs.test/3/glossary.html#term)" in out
    assert "[c](https://o.test/x)" in out and "(mailto:a@b.test)" in out
    assert '[d](https://docs.test/3/library/page_(2).html "t")' in out
    assert "![i](https://docs.test/3/library/img/p.png)" in out and "(//cdn.test/x)" in out
    based = chains.absolute_links("[a](x.html)", URL, '<base href="https://b.test/d/">')
    assert based == "[a](https://b.test/d/x.html)"


# ---------------------------------------------------------------- runner


def run(c: chains.Chains, engines: dict, url: str = URL, **kw) -> chains.ChainResult:
    kw.setdefault("converter", CONV)
    return asyncio.run(chains.Runner(c, engines, MAIN, env=kw.pop("env", {}), **kw).run(url, 5))


def full(**engines: object) -> chains.Chains:
    steps = dict(BASE["steps"])
    steps.update(engines)
    return chains.parse(doc(steps=steps))


def slots(*engines, cost: str = "free") -> dict[str, chains.Slot]:
    return {e.id: chains.Slot(e, cost) for e in engines}


def markdown_link(href: str) -> str:
    return f'<link rel="alternate" type="text/markdown" href="{href}">'


def script_page(links: str) -> EngineReply:
    return ok(
        f"<html><head><title>Views</title>{links}</head>"
        '<body><div id="root">This page requires JavaScript.</div>'
        '<script src="/app.js"></script></body></html>'
    )


def test_readable_page_skips_alternate_and_keeps_html_output() -> None:
    article = ARTICLE.replace("</p>", '<a href="/next">Next</a></p>')
    page = replace(ok(article), wall_s=0.1)
    baseline = run(full(http=["h"]), slots(FakeFetcher("h", reply=page)))
    linked = replace(page, html=article.replace("</head>", markdown_link("p.md") + "</head>"))
    http = FakeFetcher("h", reply=linked)
    result = run(full(http=["h"]), slots(http))
    assert http.calls == [URL]
    assert result.status == "ok" and result.title == "A" and result.blocks
    assert result.html == linked.html
    assert replace(result, html=article) == baseline


@pytest.mark.parametrize("shell", [True, False])
def test_http_reads_declared_markdown(shell: bool) -> None:
    links = markdown_link("/llms.txt") + markdown_link("docs/p.md")
    page = (
        script_page(links)
        if shell
        else ok(f"<head><title>Views</title>{links}</head><body>Brief</body>")
    )
    text = "# View\n\n[Next](next.md)\n\n" + "Documentation for views. " * 30
    target = "https://x.test/docs/p.md"
    alternate = EngineReply("ok", 200, target, "text/markdown; charset=utf-8", html=text)
    http = FakeFetcher("h", reply=lambda url: page if url == URL else alternate)
    browser = FakeBrowser("b")
    result = run(full(http=["h"], browser=["b"]), slots(http, browser))
    assert result.status == "ok" and result.markdown.startswith("# View")
    assert result.title == "Views" and not result.html and not result.warnings
    assert "[Next](https://x.test/docs/next.md)" in result.markdown
    assert http.calls == [URL, target] and not http.opts[-1].follow_redirects
    assert not browser.calls


def test_shell_with_intent_skips_markdown_and_reads_browser_evidence() -> None:
    page = script_page(markdown_link("p.md"))
    alternate = EngineReply("ok", 200, URL + ".md", "text/markdown", html="Dock details. " * 60)
    http = FakeFetcher("h", reply=lambda url: page if url == URL else alternate)
    product = (
        '<html><head><title>Dock</title><script type="application/ld+json">'
        '{"@context":"https://schema.org","@type":"Product","name":"Dock","sku":"A1",'
        '"offers":{"@type":"Offer","price":"12.00","priceCurrency":"GBP"}}</script>'
        f"</head><body><main><h1>Dock</h1><p>{'Dock details. ' * 60}</p></main></body></html>"
    )
    browser = FakeBrowser("b", reply=ok(product))
    runner = chains.Runner(
        full(http=["h"], browser=["b"]), slots(http, browser), MAIN, env={}, converter=CONV
    )
    result = asyncio.run(runner.run(URL, 5, opts=chains.RequestOpts(intent=Intent("product"))))
    assert http.calls == [URL] and browser.calls == [URL]
    assert result.status == "ok" and result.extraction and not result.extraction.gaps
    assert result.extraction.fields["price"].value == "12.00"


@pytest.mark.parametrize(
    "href", ["https://other.test/p.md", "/llms.txt", "/docs/LLMS-Full.TXT?v=1"]
)
def test_shell_skips_external_markdown_and_site_indexes(href: str) -> None:
    page = script_page(markdown_link(href))
    index = EngineReply(
        "ok", 200, URL + ".md", "text/markdown", html="# Index\n\n" + "All pages. " * 60
    )
    http = FakeFetcher("h", reply=lambda url: page if url == URL else index)
    browser = FakeBrowser("b", reply=ok())
    result = run(full(http=["h"], browser=["b"]), slots(http, browser))
    assert result.status == "ok" and "Part 3" in result.markdown
    assert http.calls == [URL] and browser.calls == [URL]


@pytest.mark.parametrize("text", ["", "# Sign in\n\nPlease log in to continue.", "Too short"])
def test_rejected_markdown_keeps_the_shell_and_tries_browser(text: str) -> None:
    page = script_page(markdown_link("p.md"))
    alternate = (
        EngineReply("ok", 200, URL + ".md", "text/markdown", html=text)
        if text
        else EngineReply("not_found", 404, URL + ".md")
    )
    http = FakeFetcher("h", reply=lambda url: page if url == URL else alternate)
    browser = FakeBrowser("b", reply=ok())
    result = run(full(http=["h"], browser=["b"]), slots(http, browser))
    assert http.calls == [URL, URL + ".md"] and browser.calls == [URL]
    assert result.attempts[0].outcome == "shell"
    assert result.status == "ok" and "Part 3" in result.markdown and not result.warnings


def test_http_ignores_markdown_link_in_body() -> None:
    page = script_page("").html.replace("</body>", markdown_link("p.md") + "</body>")
    http = FakeFetcher("h", reply=ok(page))
    browser = FakeBrowser("b", reply=ok())
    result = run(full(http=["h"], browser=["b"]), slots(http, browser))
    assert result.status == "ok" and http.calls == [URL] and browser.calls == [URL]


def test_http_ok_stops_the_chain():
    http, br = FakeFetcher("h", reply=ok()), FakeBrowser("b", reply=ok())
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.status == "ok" and res.step == "http" and res.engine_id == "h"
    assert res.title == "A" and "Part 3" in res.markdown and br.calls == []
    assert res.tiers_tried == ["http: ok"]


@pytest.mark.parametrize("successful_step", ["browser", "stealth"])
def test_cloudflare_managed_challenge_allows_rendering(successful_step: str):
    fixture = REPO / "tests/fixtures/extraction/cloudflare-managed-challenge.html"
    challenge = EngineReply("blocked", 403, URL, "text/html", html=fixture.read_text())
    http = FakeFetcher("h", reply=challenge)
    browser = FakeBrowser("b", reply=ok() if successful_step == "browser" else challenge)
    stealth = FakeBrowser("s", reply=ok())

    result = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, browser, stealth))

    assert result.status == "ok"
    assert result.step == successful_step
    assert "Part 3" in result.markdown
    assert result.warnings == []
    assert len(browser.calls) == 1
    assert len(stealth.calls) == (successful_step == "stealth")


@pytest.mark.parametrize(
    "url",
    [
        "https://www.bargainhardware.co.uk/search?q=sxm2",
        "https://www.etb-tech.com/catalogsearch/result/?q=sxm2",
    ],
)
def test_cloudflare_managed_challenge_persists_after_rendering(url: str):
    fixture = REPO / "tests/fixtures/extraction/cloudflare-managed-challenge.html"
    challenge = EngineReply("blocked", 403, url, "text/html", html=fixture.read_text())
    http = FakeFetcher("h", reply=challenge)
    browser = FakeBrowser("b", reply=challenge)
    stealth = FakeBrowser("s", reply=challenge)

    result = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, browser, stealth), url)

    assert result.status == "blocked"
    assert result.step == "stealth" and result.engine_id == "s"
    assert result.markdown == result.html == ""
    assert result.warnings[-2] == (
        "stealth: blocked (Cloudflare blocks automated reads (managed challenge) (HTTP 403))"
    )
    assert len(browser.calls) == len(stealth.calls) == 1


@pytest.mark.parametrize(
    ("fixture", "url", "final_url", "status", "reason"),
    [
        (
            "trustpilot",
            "https://www.trustpilot.com/review/example.com",
            "",
            403,
            "AWS WAF connection verification challenge",
        ),
        (
            "bgp-tools",
            "https://bgp.tools/as/215136",
            "https://bgp.tools/captcha?rdt=%2Fas%2F215136",
            200,
            "bgp.tools CAPTCHA page",
        ),
        (
            "allegro",
            "https://allegro.pl/listing?string=8612076171",
            "",
            403,
            "DataDome challenge",
        ),
        (
            "nvidia-marketplace",
            "https://marketplace.nvidia.com/en-gb/developer/dgx-spark/",
            "https://marketplace.nvidia.com/en-gb/enterprise/personal-ai-supercomputers/dgx-spark/",
            403,
            "Akamai access denied",
        ),
    ],
)
def test_live_barrier_excerpts_explain_block(fixture, url, final_url, status, reason):
    # Only page titles and barrier signatures were retained from the live responses.
    html = (REPO / "tests/fixtures/fetch-failures" / f"{fixture}.html").read_text()
    reply = EngineReply(
        "ok" if status == 200 else "blocked", status, final_url or url, "text/html", html=html
    )
    result = run(full(http=["h"], stealth=[]), slots(FakeFetcher("h", reply=reply)), url)
    assert result.status == "blocked" and not result.markdown and not result.engine_id
    assert result.warnings == [f"http: blocked ({reason} (HTTP {status}))"]


def test_all_failed_steps_explain_transport_and_http_errors():
    url = "https://store.group1auto.co.uk/shop/lexus/car-parts"
    http = FakeFetcher("h", reply=EngineReply("failed", 500, url, "text/html"))
    browser = FakeBrowser(
        "s",
        reply=EngineReply(
            "failed", None, url, error="private request data", transport_failure="DNS lookup failed"
        ),
    )
    config = full(http=["h"], stealth=["s"])
    result = run(config, slots(http, browser), url)
    assert result.status == "error" and not result.engine_id
    assert result.warnings == ["http: error (HTTP 500)", "stealth: error (DNS lookup failed)"]

    browser.reply = EngineReply("failed", 500, url, "text/html")
    result = run(config, slots(http, browser), url)
    assert result.warnings == ["http: error (HTTP 500)", "stealth: error (HTTP 500)"]


@pytest.mark.parametrize(
    ("url", "fixture", "fields"),
    [
        (
            "https://www.ebay.co.uk/sch/i.html?_nkw=graphics+card",
            "search",
            (
                "item 100000000001",
                r"Graphics card \[tested\]",
                "£120.00",
                "Pre-Owned",
                "Free delivery",
            ),
        ),
        (
            "https://www.ebay.co.uk/sch/i.html?_nkw=graphics+card&LH_Sold=1&LH_Complete=1",
            "sold",
            ("item 100000000004", "£98.00", "Used", "+£4.95 postage", "Sold: 12 Dec 2026"),
        ),
        (
            "https://www.ebay.com/itm/100000000005",
            "listing",
            (
                "Item ID: 100000000005",
                "US $129.95",
                "Used",
                "Example Parts Shop",
                "US $8.00 shipping",
            ),
        ),
    ],
)
def test_ebay_reads_public_markup_after_http_block(url, fixture, fields):
    html = (REPO / "tests" / "fixtures" / "ebay" / f"{fixture}.html").read_text()
    blocked = EngineReply("blocked", 403, url, "text/html", html="<h1>Access denied</h1>")
    http = FakeFetcher("scrapling-http", reply=blocked)
    browser = FakeBrowser("patchright-stealth", reply=ok(html, url))
    result = run(chains.parse(BASE), slots(http, browser), url=url, routes=routes.load())
    assert "http: blocked (HTTP 403)" in result.tiers_tried
    assert result.status == "ok" and result.engine_id == "patchright-stealth"
    assert all(field in result.markdown for field in fields)
    assert all(
        text not in result.markdown
        for text in ("Off-site advertisement", "New Listing", "Opens in a new window", "tracking=")
    )


def test_ebay_captcha_stops_before_browser():
    url = "https://www.ebay.com/sch/i.html?_nkw=graphics+card"
    html = "<main><h1>Verify you are human</h1><form><input name='answer'></form></main>"
    http = FakeFetcher("scrapling-http", reply=ok(html, url))
    browser = FakeBrowser("patchright-stealth", reply=ok())
    result = run(chains.parse(BASE), slots(http, browser), url=url)
    assert result.status == "blocked" and result.markdown == "" and browser.calls == []


def test_short_page_skips_stealth_and_paid_and_is_ok_with_a_warning():
    short = ok("<html><body><p>Hello there, a short page.</p></body></html>")
    http, br, st = FakeFetcher("h", reply=short), FakeBrowser("b", reply=short), FakeBrowser("s")
    paid = FakeFetcher("p", reply=ok())
    c = full(http=["h"], browser=["b"], stealth=["s"], paid=["p"])
    res = run(c, {**slots(http, br, st), **slots(paid, cost="paid")}, guard=AllowAll())
    # A short page that is no shell is the whole page: ok, with a warning.
    assert res.status == "ok" and res.warnings == ["short page: no step returned more than this"]
    assert st.calls == [] and paid.calls == []
    assert "stealth: skipped (page is short but not blocked)" in res.tiers_tried
    assert "paid: skipped (a free step returned the page)" in res.tiers_tried


class AllowAll:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []

    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        self.asked.append((req.step, req.engine_id, req.cost))
        return chains.Decision(True)

    async def spent(self, req: chains.GuardRequest, credits: float | None) -> None:
        return None


def test_paid_runs_only_through_the_guard():
    blocked = EngineReply("blocked", 403, URL, "text/html")
    http, paid = FakeFetcher("h", reply=blocked), FakeFetcher("p", reply=ok())
    c = full(http=["h"], paid=["p"])
    engines = {**slots(http), **slots(paid, cost="paid")}
    denied = run(c, engines)  # the default guard denies everything
    assert paid.calls == [] and denied.status == "blocked"
    assert denied.attempts[-1].outcome == "skipped" and "no spending guard" in denied.warnings[-1]
    guard = AllowAll()
    res = run(c, engines, guard=guard)
    assert res.status == "ok" and res.step == "paid" and len(paid.calls) == 1
    assert res.cost_class == "paid" and guard.asked == [("paid", "p", "paid")]


def test_metered_engine_on_a_free_step_still_asks_the_guard():
    blocked = EngineReply("blocked", 403, URL, "text/html")
    http, br = FakeFetcher("h", reply=blocked), FakeBrowser("b", reply=ok())
    res = run(full(http=["h"], browser=["b"]), {**slots(http), **slots(br, cost="metered")})
    assert br.calls == [] and res.status == "blocked"
    guard = AllowAll()
    res = run(
        full(http=["h"], browser=["b"]), {**slots(http), **slots(br, cost="metered")}, guard=guard
    )
    assert res.step == "browser" and res.cost_class == "metered" and guard.asked


def test_vpn_only_after_a_block_and_with_a_proxy():
    blocked = EngineReply("blocked", 429, URL, "text/html")

    def through_vpn(url: str) -> EngineReply:
        return ok() if http.opts[-1].proxy else blocked

    http = FakeFetcher("h", reply=through_vpn)
    c = full(http=["h"], vpn={"engines": ["h"], "proxy": "env:VPN", "when": "blocked_seen"})
    res = run(c, slots(http), env={})
    assert res.status == "blocked" and "vpn: skipped (no proxy set)" in res.tiers_tried
    res = run(c, slots(http), env={"VPN": "http://127.0.0.1:1"})
    assert res.status == "ok" and res.step == "vpn" and http.opts[-1].proxy == "http://127.0.0.1:1"
    http.calls.clear()
    fine = FakeFetcher("h", reply=ok("<body>short</body>"))
    res = run(c, slots(fine), env={"VPN": "http://127.0.0.1:1"})
    assert "vpn: skipped (no step was blocked)" in res.tiers_tried and len(fine.calls) == 1


def test_404_stops_at_the_first_step():
    gone = EngineReply("not_found", 404, URL, "text/html", html="<body>Not found</body>")
    http, br = FakeFetcher("h", reply=gone), FakeBrowser("b", reply=ok())
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.status == "error" and res.step == "http" and res.engine_id == "h"
    assert res.warnings == ["http: not_found (HTTP 404)", "Page not found (HTTP 404)"]
    assert res.tiers_tried == ["http: not_found (HTTP 404)"] and br.calls == []


def test_document_from_http_goes_to_the_doc_parser_b1():
    raw = b"PK\x03\x04" + b"\x00" * 3000
    docx = EngineReply(
        "ok", 200, "https://x.test/form", "application/vnd.openxmlformats-officedocument.x", raw=raw
    )
    http, br, docs = FakeFetcher("h", reply=docx), FakeBrowser("b"), FakeDocParser("d")
    res = run(full(http=["h"], browser=["b"], docs=["d"]), slots(http, br, docs))
    assert res.status == "ok" and res.step == "docs" and res.markdown.startswith("# Document")
    assert docs.seen == [(len(raw), docx.content_type)] and br.calls == []
    assert len(http.calls) == 1  # the bytes the http step got are reused, not fetched again
    assert res.tiers_tried[0].startswith("http: document (document (office)")
    assert "PK" not in res.markdown


def test_document_url_skips_web_steps_and_fetches_bytes_for_the_parser():
    pdf = EngineReply("ok", 200, "https://x.test/a.pdf", "application/pdf", raw=b"%PDF-1.7 x")
    http, docs = FakeFetcher("h", reply=pdf), FakeDocParser("d")
    res = run(full(http=["h"], docs=["d"]), slots(http, docs), url="https://x.test/a.pdf")
    assert res.status == "ok" and res.step == "docs" and http.opts[0].want == {"raw"}
    assert res.tiers_tried[0] == "http: document (bytes for the docs step)"
    assert [a.step for a in res.attempts][:2] == ["http", "docs"]
    nothing = run(full(http=["h"]), slots(http), url="https://x.test/a.pdf")
    assert nothing.status == "error" and "no document reader" in nothing.warnings[-1]


def test_binary_body_stops_the_chain():
    png = EngineReply("ok", 200, URL, "image/png", raw=b"\x89PNG\r\n\x1a\n")
    http, br = FakeFetcher("h", reply=png), FakeBrowser("b", reply=ok())
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.status == "error" and br.calls == [] and "binary content" in res.warnings[-1]


class MetadataOnly:
    id, version = "m", "1"

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    def select(self, html: str, url: str) -> str:
        return "<p>" + "From metadata only. " * 40 + "</p>"


def test_shell_goes_to_a_browser_and_falls_back_to_partial():
    shell_html = "<html><body><div id='app'></div></body></html>"
    meta_md_page = ok(
        "<html><head><title>T</title></head><body><div id='app'></div>"
        + "<noscript>"
        + "word " * 200
        + "</noscript></body></html>"
    )
    del shell_html

    http, br = FakeFetcher("h", reply=meta_md_page), FakeBrowser("b", reply=ok())
    res = asyncio.run(
        chains.Runner(
            full(http=["h"], browser=["b"]), slots(http, br), MetadataOnly(), env={}, converter=CONV
        ).run(URL)
    )
    assert res.step == "browser" and res.status == "ok"
    assert res.tiers_tried[0].startswith("http: shell (empty app root")
    failing = FakeBrowser("b")
    res = asyncio.run(
        chains.Runner(
            full(http=["h"], browser=["b"]),
            slots(http, failing),
            MetadataOnly(),
            env={},
            converter=CONV,
        ).run(URL)
    )
    assert res.status == "partial" and res.step == "http"
    assert res.warnings[-1].startswith("Incomplete page: empty app root")
    assert res.warnings[-1].endswith("; browser did not render more")
    # No engine plays a rendering step: still a shell, kept as partial, never ok (D2),
    # and the warning names no step the chain does not have.
    res = asyncio.run(
        chains.Runner(full(http=["h"]), slots(http), MetadataOnly(), env={}, converter=CONV).run(
            URL
        )
    )
    assert res.status == "partial" and res.warnings[-1].startswith("Incomplete page: empty app")
    assert res.warnings[-1].endswith("; this chain has no step that renders pages")


def test_rendered_shell_is_a_partial_result():
    loading = ok("<html><body><p>Loading...</p><p>Please wait</p></body></html>")
    http = FakeFetcher("h", reply=EngineReply("blocked", 403, URL, "text/html"))
    br = FakeBrowser("b", reply=loading)
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.status == "partial" and res.step == "browser"
    assert "did not finish loading" in res.warnings[-1]


def test_hash_route_skips_http():
    http, br = FakeFetcher("h", reply=ok()), FakeBrowser("b", reply=ok())
    res = run(full(http=["h"], browser=["b"]), slots(http, br), url="https://x.test/app#/r/1")
    assert http.calls == [] and res.step == "browser"


def test_engine_exception_and_unloaded_engines():
    http, ok2 = (
        FakeFetcher("h", reply=RuntimeError("boom https://x.test/secret")),
        FakeFetcher("g", reply=ok()),
    )
    res = run(full(http=["ghost", "h", "g"]), slots(http, ok2))
    assert res.tiers_tried[:2] == [
        "http: skipped (engine not loaded)",
        "http: error (RuntimeError)",
    ]
    assert res.engine_id == "g" and "h: RuntimeError" in res.warnings
    assert all("secret" not in t for t in res.tiers_tried)
    assert [a.stats()["engine"] for a in res.attempts] == ["ghost", "h", "g"]


def test_a_down_engine_runs_after_the_healthy_ones_not_never():
    a, b = FakeFetcher("a", reply=ok()), FakeFetcher("b", reply=ok())
    health = {"a": {"ok": False}}
    res = run(full(http=["a", "b"]), slots(a, b), health=health)
    assert res.engine_id == "b" and a.calls == []
    only = run(full(http=["a"]), slots(a), health=health)
    assert only.engine_id == "a" and health["a"]["ok"] is True


def test_site_browser_override():
    blocked = EngineReply("blocked", 403, URL, "text/html")
    http, b1, b2 = (
        FakeFetcher("h", reply=blocked),
        FakeBrowser("b1", reply=ok()),
        FakeBrowser("b2", reply=ok()),
    )
    steps = dict(BASE["steps"], http=["h"], browser=["b1"])
    c = chains.parse(doc(steps=steps, site=[{"match": "x.test/p", "browser": "b2"}]))
    res = run(c, slots(http, b1, b2))
    assert res.engine_id == "b2" and b1.calls == []


def test_http_only_helper():
    c = chains.http_only(["a", "b"])
    assert c.plan(URL)[0].steps == ("http",) and c.steps["http"].engines == ("a", "b")
    assert judge.DEFAULT_MIN_CHARS == c.chains["default"].min_chars


def test_the_image_ships_chains_toml():
    """The core loads chains.toml from the defaults dir at boot; the image must carry it."""
    copy_lines = [
        ln
        for ln in (REPO / "deploy" / "Containerfile").read_text().splitlines()
        if ln.startswith("COPY") and "/usr/share/frankenweb/" in ln and "engines.toml" in ln
    ]
    assert copy_lines and "chains.toml" in copy_lines[0].split()
    for ignore_file in (".containerignore", ".dockerignore"):
        ignored = (REPO / ignore_file).read_text().split()
        assert "chains.toml" not in ignored and "*.toml" not in ignored


def test_document_bytes_never_come_from_a_paid_fetcher():
    pdf = EngineReply("ok", 200, "https://x.test/a.pdf", "application/pdf", raw=b"%PDF-1.7 x")
    metered, docs = FakeFetcher("m", reply=pdf), FakeDocParser("d")
    c = full(http=["m"], docs=["d"])
    res = run(c, {**slots(docs), **slots(metered, cost="metered")}, url="https://x.test/a.pdf")
    assert metered.calls == [] and docs.calls == [] and res.status == "error"
    assert "docs: error (no document bytes)" in res.tiers_tried


def test_not_found_names_the_engine_version():
    gone = EngineReply("not_found", 404, URL, "text/html")
    res = run(full(http=["h"]), slots(FakeFetcher("h", version="9.9", reply=gone)))
    assert (res.engine_id, res.engine_version, res.step) == ("h", "9.9", "http")


def test_paid_runs_last_whatever_the_configured_order():
    """D1 (reviewer P6): paid first in a local chain or FETCH_TIERS still runs last."""
    local = tomllib.loads('[chain.default]\nsteps = ["paid", "http"]\n')
    d = doc()
    d["steps"].update(http="http", paid="cloud")
    c = chains.parse(chains.merge(d, local))
    assert c.plan(URL)[0].steps == ("paid", "http")  # the configured order is kept
    http, cloud = FakeFetcher("http", reply=ok()), FakeFetcher("cloud", reply=ok())
    guard = AllowAll()
    res = run(c, {**slots(http), **slots(cloud, cost="paid")}, guard=guard)
    assert res.step == "http" and cloud.calls == [] and guard.asked == []
    assert res.tiers_tried == ["http: ok"]
    env_order = chains.apply_env(chains.parse(d), {"FETCH_TIERS": "firecrawl,http"})
    assert env_order.plan(URL)[0].steps == ("paid", "http")
    res = run(env_order, {**slots(http), **slots(cloud, cost="paid")}, guard=guard)
    assert res.step == "http" and cloud.calls == []
    # A paid-only chain stays legitimate: paid runs, through the guard.
    only = chains.apply_env(chains.parse(d), {"FETCH_TIERS": "firecrawl"})
    res = run(only, {**slots(http), **slots(cloud, cost="paid")}, guard=guard)
    assert (
        res.step == "paid" and cloud.calls == [URL] and guard.asked == [("paid", "cloud", "paid")]
    )
    assert chains.paid_last(("paid", "docs")) == ["docs", "paid"]


def test_error_reply_with_a_document_body_escalates_n2():
    """Reviewer P3b and P3c: a 5xx is a failed step, never a binary stop or a document."""
    for reply in (
        EngineReply("failed", 500, URL, "image/png", raw=b"\x89PNG\r\n\x00\x00"),
        EngineReply("failed", 503, URL, "application/octet-stream", raw=b"%PDF-1.7 x"),
    ):
        http, br, docs = (
            FakeFetcher("h", reply=reply),
            FakeBrowser("b", reply=ok()),
            FakeDocParser("d"),
        )
        res = run(full(http=["h"], browser=["b"], docs=["d"]), slots(http, br, docs))
        assert res.step == "browser" and res.status == "ok" and docs.calls == []
        assert res.tiers_tried[0] == f"http: error (HTTP {reply.http_status})"


def test_misdecoded_page_from_the_real_http_engine_is_not_a_binary_stop_n1(monkeypatch):
    """Reviewer P3: the real HttpEngine decodes cp1251 as UTF-8; the chain goes on."""
    from types import SimpleNamespace

    import scrapling.fetchers as sf

    from frankenweb.engines.scrapling import HttpEngine

    cyr = ("Привет мир, это страница на русском языке. " * 60).encode("cp1251")
    body = (
        b"<html><head><title>"
        + cyr[:300]
        + b"</title></head><body><p>"
        + cyr
        + b"</p></body></html>"
    )
    resp = SimpleNamespace(
        status=200, headers={"content-type": "text/html"}, body=body, url=URL, encoding="utf-8"
    )

    async def get(url, **kw):
        return resp

    monkeypatch.setattr(sf.AsyncFetcher, "get", staticmethod(get))
    http = HttpEngine(EngineContext("h", "0.5.1", {}))
    br = FakeBrowser("b", reply=ok())
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    # Judged as text again (the fork rule): the chain does not stop on it. The long
    # mis-decoded text passes as the page; charset detection is the engine's job.
    assert res.status == "ok" and res.tiers_tried == ["http: ok"]


def test_text_typed_document_reaches_the_parser_as_bytes_n3(monkeypatch):
    """Reviewer P4: text/rtf is a document; the engine honours want={"raw"} for its bytes."""
    from types import SimpleNamespace

    import scrapling.fetchers as sf

    from frankenweb.engines.scrapling import HttpEngine

    body = b"{\\rtf1\\ansi hello}" * 50
    resp = SimpleNamespace(
        status=200, headers={"content-type": "text/rtf"}, body=body, url=URL, encoding="utf-8"
    )
    gets: list[str] = []

    async def get(url, **kw):
        gets.append(url)
        return resp

    monkeypatch.setattr(sf.AsyncFetcher, "get", staticmethod(get))
    http = HttpEngine(EngineContext("h", "0.5.1", {}))
    parser = FakeDocParser("d")
    res = run(full(http=["h"], docs=["d"]), slots(http, parser))
    assert parser.seen == [(len(body), "text/rtf")] and res.step == "docs" and res.status == "ok"
    assert len(gets) == 2  # the page as text, then its bytes for the parser
    assert res.tiers_tried[:3] == [
        "http: document (document (office): needs a document reader)",
        "http: document (bytes for the docs step)",
        "docs: ok",
    ]


# ---------------------------------------------------------------- escalation rules (F2)


class TableMain:
    """Main content with fixed markdown per HTML, else the real extractor. The
    runner() helper pairs it with TableConverter, which turns a page it knows into
    the fixed Markdown."""

    id, version = "table", "1"

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    def select(self, html: str, url: str) -> str:
        return html if html in self.pages else MAIN.select(html, url)


class TableConverter:
    id, version = "table-conv", "1"

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    def convert(self, html: str, base_url: str) -> str:
        return self.pages[html] if html in self.pages else CONV.convert(html, base_url)

    def convert_page(self, html: str, base_url: str) -> str:
        return self.pages[html] if html in self.pages else CONV.convert_page(html, base_url)


APP_ROOT = "<html><head><title>T</title></head><body><div id='app'></div></body></html>"
BLOCKED = EngineReply("blocked", 403, URL, "text/html")
SHORT = "<html><body><p>Hello there, a short page.</p></body></html>"


def runner(c: chains.Chains, engines: dict, main, **kw) -> chains.ChainResult:
    """run() with another main-content engine."""
    kw.setdefault("converter", TableConverter(main.pages) if isinstance(main, TableMain) else CONV)
    return asyncio.run(chains.Runner(c, engines, main, env={}, **kw).run(URL, 5))


def test_a_free_engine_on_the_paid_step_still_asks_the_guard_m2():
    http, p = FakeFetcher("h", reply=BLOCKED), FakeFetcher("p", reply=ok())
    c, engines = full(http=["h"], paid=["p"]), slots(http, p)  # p claims to be free
    res = run(c, engines)
    assert p.calls == [] and res.status == "blocked"
    guard = AllowAll()
    res = run(c, engines, guard=guard)
    assert guard.asked == [("paid", "p", "free")] and res.step == "paid"


def test_paid_runs_after_a_partial_http_page_m6():
    main = TableMain({APP_ROOT: "From metadata only. " * 40})
    http, p = FakeFetcher("h", reply=ok(APP_ROOT)), FakeFetcher("p", reply=ok())
    guard = AllowAll()
    res = runner(
        full(http=["h"], paid=["p"]), {**slots(http), **slots(p, cost="paid")}, main, guard=guard
    )
    assert res.tiers_tried[0].startswith("http: shell (empty app root")
    assert res.step == "paid" and res.status == "ok" and len(p.calls) == 1


def test_paid_never_runs_after_a_free_browser_loaded_the_page_m7():
    loading = ok("<html><body><p>Loading...</p><p>Please wait</p></body></html>")
    http, br, p = (
        FakeFetcher("h", reply=BLOCKED),
        FakeBrowser("b", reply=loading),
        FakeFetcher("p", reply=ok()),
    )
    guard = AllowAll()
    res = run(
        full(http=["h"], browser=["b"], paid=["p"]),
        {**slots(http, br), **slots(p, cost="paid")},
        guard=guard,
    )
    assert p.calls == [] and guard.asked == []
    assert res.status == "partial" and res.step == "browser"
    assert "paid: skipped (a free browser loaded the page)" in res.tiers_tried


def test_a_declined_paid_step_alone_is_blocked_m51():
    failed = EngineReply("failed", 500, URL, "text/html", html="<body>server error</body>")
    http, p = FakeFetcher("h", reply=failed), FakeFetcher("p", reply=ok())
    res = run(full(http=["h"], paid=["p"]), {**slots(http), **slots(p, cost="paid")})
    assert p.calls == [] and res.status == "blocked"
    assert res.tiers_tried[0] == "http: error (HTTP 500)"
    assert res.tiers_tried[-1].startswith("paid: skipped (")


def test_stealth_runs_after_a_block_even_with_a_short_page_m5():
    http, br = FakeFetcher("h", reply=BLOCKED), FakeBrowser("b", reply=ok(SHORT))
    st = FakeBrowser("s", reply=ok())
    res = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, br, st))
    assert len(st.calls) == 1 and res.step == "stealth" and res.status == "ok"


def test_an_engine_exception_counts_as_a_block_for_the_vpn_step_m8():
    def through_vpn(url: str) -> EngineReply:
        if http.opts[-1].proxy:
            return ok()
        raise RuntimeError("connection reset")

    http = FakeFetcher("h", reply=through_vpn)
    c = full(http=["h"], vpn={"engines": ["h"], "proxy": "env:VPN", "when": "blocked_seen"})
    res = run(c, slots(http), env={"VPN": "http://127.0.0.1:1"})
    assert res.tiers_tried[0] == "http: error (RuntimeError)"
    assert res.step == "vpn" and res.status == "ok"


def test_a_short_real_page_beats_a_loading_skeleton_m44():
    skeleton = "Loading...\n\nPlease wait\n\nLoading...\n\n" + "Menu " * 30
    main = TableMain({APP_ROOT: skeleton})
    assert judge.loading_shell(skeleton) and len(skeleton) > len("Hello there, a short page.")
    http, br = FakeFetcher("h", reply=ok(APP_ROOT)), FakeBrowser("b", reply=ok(SHORT))
    res = runner(full(http=["h"], browser=["b"]), slots(http, br), main)
    assert res.tiers_tried[0].startswith("http: shell (")
    assert res.step == "browser" and res.status == "partial"
    assert "short page" in res.warnings[-1]


def test_two_shells_keep_the_longer_one_m45():
    loading_html = "<html><body><p>Loading...</p><p>Please wait</p></body></html>"
    long_loading = "Loading...\n\nPlease wait\n\n" + "Navigation link. " * 60
    main = TableMain({APP_ROOT: "From metadata only. " * 25, loading_html: long_loading})
    http, br = FakeFetcher("h", reply=ok(APP_ROOT)), FakeBrowser("b", reply=ok(loading_html))
    res = runner(full(http=["h"], browser=["b"]), slots(http, br), main)
    assert res.tiers_tried[0].startswith("http: shell (empty app root")
    assert res.tiers_tried[1].startswith("browser: shell (loading placeholders")
    assert res.step == "browser" and res.status == "partial"
    assert "did not finish loading" in res.warnings[-1]
    # The other way round, the longer http text wins.
    main = TableMain({APP_ROOT: "From metadata only. " * 40, loading_html: "Loading...\n\nWait"})
    res = runner(full(http=["h"], browser=["b"]), slots(http, br), main)
    assert res.step == "http" and res.status == "partial"


def test_a_short_document_from_the_paid_step_is_judged_as_a_document_m46():
    pdf_url = "https://x.test/form.pdf"
    p = FakeFetcher(
        "p", reply=EngineReply("ok", 200, pdf_url, "application/pdf", html="<p>Form A.</p>")
    )
    guard = AllowAll()
    custom = doc()
    custom["chain"]["documents"]["steps"] = ["docs", "paid"]
    custom["steps"]["docs"] = []  # explicit paid-only test plan
    custom["steps"]["paid"] = ["p"]
    res = run(chains.parse(custom), slots(p, cost="paid"), url=pdf_url, guard=guard)
    assert guard.asked == [("paid", "p", "paid")] and len(p.calls) == 1
    assert res.step == "paid" and res.status == "ok" and "Form A." in res.markdown


def test_main_content_selects_html_q1():
    """Plan section 7: select() gives the main content as HTML. The one-pass markdown()
    is no role: an engine with only that does not play main_content."""
    from frankenweb.engines.base import MainContent as MainContentRole
    from frankenweb.engines.base import roles_of

    page = (
        "<html><head><title>A</title></head><body><nav>Site menu</nav><article>"
        + "<h2>Part</h2><p>"
        + "word " * 80
        + '<a href="#x">anchor</a></p><table><tr><td>a1</td><td>b1</td></tr></table>'
        + "</article></body></html>"
    )
    out = MAIN.select(page, URL)
    assert "<table>" in out and "a1" in out and 'href="#x"' in out and "word word" in out
    assert MAIN.select("<html><body></body></html>", URL) == ""
    assert "main_content" in roles_of(MAIN) and isinstance(MAIN, MainContentRole)

    class OnlyMarkdown:
        id, version = "m", "1"

        async def start(self) -> None: ...

        async def stop(self) -> None: ...

        async def health(self) -> Health:
            return Health(True)

        def markdown(self, html: str, url: str) -> str:
            return ""

    assert not isinstance(OnlyMarkdown(), MainContentRole)


def test_proxy_values_stay_out_of_repr_q7():
    from frankenweb.engines.base import BrowserOpts, FetchOpts

    secret = "socks5://user:hunter2@proxy.invalid:1080"
    assert "hunter2" not in repr(FetchOpts(proxy=secret))
    assert "hunter2" not in repr(BrowserOpts(proxy=secret))


def test_a_document_from_the_paid_step_is_not_fetched_twice_m15():
    """paid can be the step that finds a document: after the switch it never runs again."""
    pdf = EngineReply("ok", 200, URL, "application/pdf", raw=b"%PDF-1.7 x")
    http, p = FakeFetcher("h", reply=BLOCKED), FakeFetcher("p", reply=pdf)
    guard = AllowAll()
    res = run(
        full(http=["h"], paid=["p"], docs=[]), {**slots(http), **slots(p, cost="paid")}, guard=guard
    )
    assert len(p.calls) == 1 and guard.asked == [("paid", "p", "paid")]
    assert res.tiers_tried[-2:] == [
        "paid: document (document (pdf): needs a document reader)",
        "docs: skipped (no engine plays this step)",
    ]
    assert "no document reader" in res.warnings[-1]


@pytest.mark.parametrize(
    ("code", "first"), [(404, "not_found (HTTP 404)"), (410, "not_found (HTTP 410)")]
)
def test_a_gone_document_stops_before_the_parser_and_paid_r1(monkeypatch, code, first):
    """Reviewer P10: the real http engine's bytes fetch gets a 404 for a .pdf URL."""
    from types import SimpleNamespace

    import scrapling.fetchers as sf

    from frankenweb.engines.scrapling import HttpEngine

    pdf_url = "https://x.test/a.pdf"
    resp = SimpleNamespace(
        status=code,
        headers={"content-type": "text/html"},
        body=b"<html><body>Not Found</body></html>",
        url=pdf_url,
        encoding="utf-8",
    )

    async def get(url, **kw):
        return resp

    monkeypatch.setattr(sf.AsyncFetcher, "get", staticmethod(get))
    http = HttpEngine(EngineContext("h", "0.5.1", {}))
    parser = FakeDocParser("d")
    p = FakeFetcher("p", reply=ok(url=pdf_url))
    guard = AllowAll()
    engines = {**slots(http, parser), **slots(p, cost="paid")}
    res = run(full(http=["h"], docs=["d"], paid=["p"]), engines, url=pdf_url, guard=guard)
    assert res.tiers_tried == [f"http: {first}"]
    assert res.status == "error" and res.step == "http" and res.engine_id == "h"
    assert res.engine_version == "0.5.1"
    assert parser.seen == [] and p.calls == [] and guard.asked == []


def test_blocked_document_bytes_are_recorded_as_blocked_r1():
    pdf_url = "https://x.test/a.pdf"
    http = FakeFetcher("h", reply=EngineReply("blocked", 403, pdf_url, "text/html", raw=b"no"))
    parser = FakeDocParser("d")
    res = run(full(http=["h"], docs=["d"]), slots(http, parser), url=pdf_url)
    assert res.tiers_tried[:2] == [
        "http: blocked (no bytes (HTTP 403))",
        "docs: error (no document bytes)",
    ]
    assert parser.seen == []


@pytest.mark.parametrize(
    ("code", "want"),
    [
        (200, "ok"),
        (404, "not_found"),
        (410, "not_found"),
        (403, "blocked"),
        (429, "blocked"),
        (500, "failed"),
    ],
)
def test_raw_bytes_replies_map_the_status_like_text_replies_r1(monkeypatch, code, want):
    from types import SimpleNamespace

    import scrapling.fetchers as sf

    from frankenweb.engines.base import FetchOpts
    from frankenweb.engines.scrapling import HttpEngine

    resp = SimpleNamespace(
        status=code, headers={"content-type": "application/pdf"}, body=b"%PDF", url=URL
    )

    async def get(url, **kw):
        return resp

    monkeypatch.setattr(sf.AsyncFetcher, "get", staticmethod(get))
    http = HttpEngine(EngineContext("h", "0.5.1", {}))
    reply = asyncio.run(http.fetch(URL, FetchOpts(want=frozenset({"raw"}))))
    assert reply.status == want and reply.raw == b"%PDF"


def test_the_document_switch_keeps_paid_last_v12():
    """Reviewer V12: a documents chain that names paid first, a document found by http."""
    d = doc()
    d["steps"] = {**BASE["steps"], "http": "h", "docs": "d", "paid": "p"}
    d["chain"] = {**BASE["chain"], "documents": {"steps": ["paid", "docs"], "min_chars": 0}}
    c = chains.parse(d)
    url = "https://x.test/download?id=1"
    http = FakeFetcher("h", reply=EngineReply("ok", 200, url, "application/pdf", raw=b"%PDF-1.7 x"))
    p = FakeFetcher("p", reply=ok(url=url))
    guard = AllowAll()
    res = run(c, {**slots(http, FakeDocParser("d")), **slots(p, cost="paid")}, url=url, guard=guard)
    assert res.step == "docs" and res.status == "ok"
    assert p.calls == [] and guard.asked == []


# ---------------------------------------------------------------- request options and guard


class Ledger:
    """A guard that allows (or denies) and keeps every allow() and spent() it got."""

    def __init__(self, allow: bool = True) -> None:
        self.allowed = allow
        self.asked: list[chains.GuardRequest] = []
        self.spends: list[tuple[chains.GuardRequest, float | None]] = []

    async def allow(self, req: chains.GuardRequest) -> chains.Decision:
        self.asked.append(req)
        return chains.Decision(self.allowed, "" if self.allowed else "no")

    async def spent(self, req: chains.GuardRequest, credits: float | None) -> None:
        self.spends.append((req, credits))


WIDGET_PAGE = (
    "<html><body><p>Visitors can collect a printed map at the front desk on weekdays.</p>"
    "<map-widget></map-widget><script src=/bundle.js></script></body></html>"
)


@pytest.mark.parametrize("cost", ["free", "metered", "paid"])
@pytest.mark.parametrize("allow", [True, False])
def test_readable_widget_stops_http_before_backup(cost: str, allow: bool) -> None:
    http = FakeFetcher("h", reply=ok(WIDGET_PAGE))
    backup, paid = FakeFetcher("backup", reply=ok()), FakeFetcher("p", reply=ok())
    guard = Ledger(allow)
    res = run(
        full(http=["h", "backup"], paid=["p"]),
        {**slots(http), **slots(backup, cost=cost), **slots(paid, cost="paid")},
        guard=guard,
    )
    assert not guard.asked and not guard.spends
    assert not backup.calls and not paid.calls
    assert all(a.engine != "backup" for a in res.attempts)
    assert res.status == "ok" and res.engine_id == "h" and res.attempts[0].outcome == "thin"


@pytest.mark.parametrize("recover", [False, True])
def test_readable_widget_keeps_render_ties_and_free_recovery(recover: bool) -> None:
    http = FakeFetcher("h", reply=ok(WIDGET_PAGE))
    changed = WIDGET_PAGE.replace("front", "north")
    browser = FakeBrowser("b", reply=ok(SHORT if recover else changed))
    stealth = FakeBrowser("s", reply=ok())
    res = run(
        full(http=["h"], browser=["b"], stealth=["s"] if recover else []),
        slots(http, browser, stealth),
    )
    assert res.status == "ok"
    if recover:
        assert res.step == "stealth" and "Part 3" in res.markdown
    else:
        assert res.step == "browser" and "north desk" in res.markdown


LOADING_MESSAGE = "Loading your order... Please wait while we retrieve the latest delivery details."
LONG_LOADING_MESSAGE = (
    "Loading your order... Please wait while we retrieve all the delivery information "
    "before displaying the complete shipment details for your order."
)
WEAK_MOUNT = "<div id=react-root></div><script src=/bundle.js></script>"
INLINE_CODE = "<script>" + "x();" * 420 + "</script>"


def loading_page(message: str, evidence: str) -> str:
    return f"<html><body><p>{message}</p>{evidence}</body></html>"


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("evidence", [WEAK_MOUNT, INLINE_CODE], ids=["weak", "inline"])
def test_single_loading_message_is_not_readable_prose(evidence: str, recover: bool) -> None:
    assert judge.loading_shell(LOADING_MESSAGE) is None
    html = loading_page(LOADING_MESSAGE, evidence)
    http, stealth = FakeFetcher("h", reply=ok(html)), FakeBrowser("s", reply=ok())
    res = run(full(http=["h"], stealth=["s"] if recover else []), slots(http, stealth))
    assert res.attempts[0].outcome == "shell"
    if recover:
        assert res.status == "ok" and res.step == "stealth" and "Part 3" in res.markdown
    else:
        assert res.status == "partial" and res.step == "http" and LOADING_MESSAGE in res.markdown


@pytest.mark.parametrize(
    ("fixture", "size", "status", "expected"),
    [
        ("partsouq", 202_643, "ok", "[8601 **RADIO RECEIVER & AMPLIFIER & CONDENSER**]"),
        ("choose", 357_481, "partial", "\n\nLexus LBX\n\n"),
        ("ct", 362_847, "ok", "Lexus CT 2010-2021"),
        ("lexus", 452_485, "partial", "Explore Genuine Parts"),
    ],
)
def test_sparse_render_recovers_main_content(
    fixture: str, size: int, status: str, expected: str
) -> None:
    source = (REPO / "tests" / "fixtures" / "rendered-shell" / f"{fixture}.html").read_text()
    # Restore the size of inline assets removed during scrubbing.
    padding = size - len(source) - len("<style>/**/</style>")
    html = source.replace("</head>", f"<style>/*{'x' * padding}*/</style></head>")
    assert len(html) == size
    reply = ok(html)
    _, baseline, _ = chains.convert(reply, MAIN, CONV)
    assert expected in baseline
    http, stealth = FakeFetcher("h", reply=reply), FakeBrowser("s", reply=reply)
    native = run(full(http=["h"], stealth=["s"]), slots(http, stealth))
    assert native.status == status and expected in native.markdown
    # Exercise the recovery contract with a selector that actually omits the details.
    short = "Partial description. " * 25
    assert judge.rendered_shell(short, html)
    result = runner(full(http=["h"], stealth=["s"]), slots(http, stealth), TableMain({html: short}))
    assert result.step == "stealth" and result.status == status, result.tiers_tried
    assert expected in result.markdown
    assert len(result.markdown) > len(short)
    if status == "partial":
        assert any("stealth main-content retry" in note for note in result.warnings)
    if fixture == "lexus":
        assert (
            "Our highly trained technicians will only ever fit genuine Lexus parts."
            in result.markdown
        )
    if fixture == "partsouq":
        assert "/radio-receiver-amplifier-condenser-d9he/plain/)" in result.markdown


@pytest.mark.parametrize("attribute", ["hidden", "inert", 'style="DISPLAY: none !important"'])
def test_sparse_render_with_hidden_main_stays_partial(attribute: str) -> None:
    source = (REPO / "tests" / "fixtures" / "rendered-shell" / "choose.html").read_text()
    html = source.replace("</head>", f"<style>/*{'x' * 350_000}*/</style></head>")
    html = html.replace("<body>", f"<body {attribute}>")
    http, stealth = FakeFetcher("h", reply=ok(html)), FakeBrowser("s", reply=ok(html))
    native = run(full(http=["h"], stealth=["s"]), slots(http, stealth))
    assert native.status == "error" and not native.markdown
    # With a visible excerpt, the retry must still leave the hidden main alone.
    result = runner(full(http=["h"], stealth=["s"]), slots(http, stealth), SelectOnly())
    assert result.status == "partial", result.tiers_tried
    assert "Lexus LBX" not in result.markdown


def test_short_main_content_on_large_browser_page_continues_to_stealth() -> None:
    source = (REPO / "tests" / "fixtures" / "rendered-shell" / "lexus.html").read_text()
    html = source.replace("</head>", f"<style>/*{'x' * 450_000}*/</style></head>")
    http = FakeFetcher("h", reply=ok(html))
    browser = FakeBrowser("b", reply=ok(html))
    stealth = FakeBrowser("s", reply=ok(ARTICLE))
    result = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, browser, stealth))
    assert (
        next(attempt for attempt in result.attempts if attempt.step == "browser").outcome == "shell"
    )
    assert result.step == "stealth" and result.status == "ok"
    assert "Part 3" in result.markdown
    assert len(result.markdown) > 2_222


def test_main_content_retry_survives_comment_and_later_shell() -> None:
    source = (REPO / "tests" / "fixtures" / "rendered-shell" / "lexus.html").read_text()
    html = source.replace("</head>", f"<style>/*{'x' * 450_000}*/</style></head>")
    html = html.replace("<main>", "<main><!-- promo slot -->", 1)
    http = FakeFetcher("h", reply=ok(html))
    browser = FakeBrowser("b", reply=ok(html))
    stealth = FakeBrowser("s", reply=ok(html.replace("<main>", "<main hidden>", 1)))
    native = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, browser, stealth))
    assert native.status == "partial" and "Explore Genuine Parts" in native.markdown
    result = runner(
        full(http=["h"], browser=["b"], stealth=["s"]), slots(http, browser, stealth), SelectOnly()
    )
    assert any(a.step == "stealth" and a.outcome == "shell" for a in result.attempts)
    assert result.step == "browser" and result.status == "partial"
    assert "Explore Genuine Parts" in result.markdown
    assert any("browser main-content retry" in note for note in result.warnings)


def test_sparse_render_keeps_price_and_excludes_unavailable_main_content() -> None:
    source = (REPO / "tests" / "fixtures" / "rendered-shell" / "lexus.html").read_text()
    html = source.replace("</head>", f"<style>/*{'x' * 265_000}*/</style></head>")
    html = html.replace(
        "<main>",
        '<aside class="product_main"><h1>Oil filter</h1>'
        '<p class="price_color">£12.99</p></aside>'
        '<main><div style="display: none">Hidden offer</div><div inert>Inactive offer</div>',
    )
    reply = ok(html)
    http, stealth = FakeFetcher("h", reply=reply), FakeBrowser("s", reply=reply)
    result = run(full(http=["h"], stealth=["s"]), slots(http, stealth))
    assert result.step == "stealth" and result.status == "ok", result.tiers_tried
    assert "Explore Genuine Parts" in result.markdown
    assert "Hidden offer" not in result.markdown and "Inactive offer" not in result.markdown
    assert ProductFacts(Price(12.99, "GBP")) in result.blocks


@pytest.mark.parametrize("key", ["widget", "j3", "j8"])
@pytest.mark.parametrize("step", ["browser", "stealth"])
@pytest.mark.parametrize("evidence", [WEAK_MOUNT, INLINE_CODE], ids=["weak", "inline"])
def test_winning_loading_render_stays_partial(key: str, step: str, evidence: str) -> None:
    pages = REPO / "tests" / "fixtures" / "script-app"
    source = WIDGET_PAGE if key == "widget" else (pages / f"{key}.html").read_text()
    message = LOADING_MESSAGE if key == "widget" else LONG_LOADING_MESSAGE
    http = FakeFetcher("h", reply=ok(source))
    renderer = FakeBrowser("b", reply=ok(loading_page(message, evidence)))
    paid = FakeFetcher("p", reply=ok())
    guard = Ledger()
    res = run(
        full(http=["h"], paid=["p"], **{step: ["b"]}),
        {**slots(http, renderer), **slots(paid, cost="paid")},
        guard=guard,
    )
    assert res.step == step and res.markdown.strip() == message
    assert not guard.asked and not guard.spends and not paid.calls
    assert res.status == "partial" and "loading placeholder" in res.warnings[-1]


@pytest.mark.parametrize(
    ("render", "winner", "status"),
    [
        (loading_page("Loading...", WEAK_MOUNT), "http", "ok"),
        (loading_page(LOADING_MESSAGE, ""), "browser", "ok"),
        (loading_page(LOADING_MESSAGE, "<script src=/tag.js></script>"), "browser", "ok"),
        (
            loading_page(LOADING_MESSAGE, "<p>Delivery date confirmed.</p>" + INLINE_CODE),
            "browser",
            "ok",
        ),
        (
            loading_page(LOADING_MESSAGE, "<div id=root>Map</div><script src=/b.js></script>"),
            "browser",
            "ok",
        ),
        (loading_page("Loading...", "<p>Please wait</p>"), "http", "partial"),
    ],
    ids=["shorter", "alone", "external", "other-text", "filled", "two-markers"],
)
def test_loading_render_controls(render: str, winner: str, status: str) -> None:
    http = FakeFetcher("h", reply=ok(WIDGET_PAGE))
    browser = FakeBrowser("b", reply=ok(render))
    res = run(full(http=["h"], browser=["b"]), slots(http, browser))
    assert res.step == winner and res.status == status, res.tiers_tried


def test_loading_render_allows_later_full_recovery() -> None:
    http = FakeFetcher("h", reply=ok(WIDGET_PAGE))
    browser = FakeBrowser("b", reply=ok(loading_page(LOADING_MESSAGE, WEAK_MOUNT)))
    stealth = FakeBrowser("s", reply=ok())
    res = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, browser, stealth))
    assert res.step == "stealth" and res.status == "ok" and "Part 3" in res.markdown


@pytest.mark.parametrize("key", ["j3", "j8"])
@pytest.mark.parametrize("step", ["browser", "stealth"])
def test_winning_short_render_with_empty_root_stays_partial(key: str, step: str) -> None:
    pages = REPO / "tests" / "fixtures" / "script-app"
    http = FakeFetcher("h", reply=ok((pages / f"{key}.html").read_text()))
    # The navigation alone no longer supplies the text of a winning render.
    source = (pages / "n1.html").read_text()
    assert not chains.convert(ok(source), MAIN, CONV)[1].strip()
    render = source.replace("<body>", "<body><p>Products " + "In stock. " * 15 + "</p>")
    renderer = FakeBrowser("b", reply=ok(render))
    paid = FakeFetcher("p", reply=ok())
    guard = Ledger()
    res = run(
        full(http=["h"], paid=["p"], **{step: ["b"]}),
        {**slots(http, renderer), **slots(paid, cost="paid")},
        guard=guard,
    )
    assert res.step == step and "Products" in res.markdown
    assert res.status == "partial"
    assert "empty mount #root" in res.warnings[-1]
    assert not guard.asked and not guard.spends and not paid.calls


def test_request_opts_reach_every_engine_call_and_the_guard():
    from frankenweb.engines.base import PageWait

    wait = PageWait(selector="#main", ms=500)
    opts = chains.RequestOpts(wait=wait, session="shop", fresh=True, ocr=True)
    http, br = FakeFetcher("h", reply=BLOCKED), FakeFetcher("p", reply=ok())
    browser = FakeBrowser("b", reply=BLOCKED)
    guard = Ledger()
    c = full(http=["h"], browser=["b"], paid=["p"])
    engines = {**slots(http, browser), **slots(br, cost="paid")}
    runner = chains.Runner(c, engines, MAIN, guard=guard, env={}, converter=CONV)
    res = asyncio.run(runner.run(URL, 5, None, opts))
    assert res.step == "paid" and res.status == "ok"
    assert http.opts[0].wait == wait and browser.opts[0].wait == wait and br.opts[0].wait == wait
    (req,) = guard.asked
    assert req.opts is opts and req.url == URL and req.step == "paid" and req.engine_id == "p"
    assert req.cost == "paid" and req.estimate is None
    # No options: the engines get no wait, the guard gets the defaults.
    guard = Ledger()
    asyncio.run(chains.Runner(c, engines, MAIN, guard=guard, env={}, converter=CONV).run(URL, 5))
    assert http.opts[-1].wait is None and guard.asked[0].opts == chains.RequestOpts()


def test_request_opts_keep_the_approver_out_of_repr_and_equality():
    async def approver(question: str) -> chains.Decision:
        return chains.Decision(True)

    opts = chains.RequestOpts(session="shop", approver=approver)
    assert "approver" not in repr(opts) and opts == chains.RequestOpts(session="shop")


def test_the_guard_is_told_what_an_allowed_call_spent():
    paid = FakeFetcher(
        "p", reply=EngineReply("ok", 200, URL, "text/html", html=ARTICLE, credits=2.5)
    )
    http = FakeFetcher("h", reply=BLOCKED)
    guard = Ledger()
    res = run(
        full(http=["h"], paid=["p"]), {**slots(http), **slots(paid, cost="paid")}, guard=guard
    )
    assert res.status == "ok" and res.credits == 2.5
    assert len(guard.spends) == 1 and guard.spends[0] == (guard.asked[0], 2.5)
    assert guard.spends[0][0] is guard.asked[0]


def test_a_failed_paid_reply_still_reports_its_credits():
    """The spend is reported before the judge: a refused page may still have cost."""
    paid = FakeFetcher("p", reply=EngineReply("blocked", 403, URL, "text/html", credits=1.0))
    http = FakeFetcher("h", reply=BLOCKED)
    guard = Ledger()
    res = run(
        full(http=["h"], paid=["p"]), {**slots(http), **slots(paid, cost="paid")}, guard=guard
    )
    assert res.status != "ok" and [c for _, c in guard.spends] == [1.0]


def test_a_paid_call_that_raises_reports_an_unknown_cost():
    paid = FakeFetcher("p", reply=RuntimeError("boom"))
    http = FakeFetcher("h", reply=BLOCKED)
    guard = Ledger()
    run(full(http=["h"], paid=["p"]), {**slots(http), **slots(paid, cost="paid")}, guard=guard)
    assert [c for _, c in guard.spends] == [None] and len(guard.asked) == 1


def test_no_spend_for_a_denied_call_or_a_free_step():
    paid = FakeFetcher("p", reply=ok())
    http = FakeFetcher("h", reply=BLOCKED)
    guard = Ledger(allow=False)
    run(full(http=["h"], paid=["p"]), {**slots(http), **slots(paid, cost="paid")}, guard=guard)
    assert len(guard.asked) == 1 and guard.spends == [] and paid.calls == []
    guard = Ledger()
    res = run(full(http=["h"]), slots(FakeFetcher("h", reply=ok())), guard=guard)
    assert res.status == "ok" and guard.asked == [] and guard.spends == []


def test_a_metered_engine_on_a_free_step_is_guarded_and_accounted():
    http = FakeFetcher(
        "h", reply=EngineReply("ok", 200, URL, "text/html", html=ARTICLE, credits=0.1)
    )
    guard = Ledger()
    res = run(full(http=["h"]), slots(http, cost="metered"), guard=guard)
    assert res.status == "ok" and res.cost_class == "metered"
    assert [(r.step, r.cost) for r in guard.asked] == [("http", "metered")]
    assert [c for _, c in guard.spends] == [0.1]


def test_deny_all_is_a_guard_and_spends_nothing():
    guard = chains.DenyAll()
    req = chains.GuardRequest(URL, "paid", "p", "paid")
    decision = asyncio.run(guard.allow(req))
    assert not decision.allowed and asyncio.run(guard.spent(req, 1.0)) is None


def test_a_metered_parser_is_asked_only_once_the_bytes_are_there():
    """The bytes come before the guard: a 404 document never asks about the parser."""
    pdf_url = "https://x.test/a.pdf"
    gone = FakeFetcher("h", reply=EngineReply("not_found", 404, pdf_url, "text/html"))
    parser = FakeDocParser("d")
    guard = Ledger()
    c = full(http=["h"], docs=["d"])
    res = run(c, {**slots(gone), **slots(parser, cost="metered")}, url=pdf_url, guard=guard)
    assert res.tiers_tried == ["http: not_found (HTTP 404)"] and guard.asked == []
    pdf = EngineReply("ok", 200, pdf_url, "application/pdf", raw=b"%PDF-1.7 x")
    guard = Ledger()
    res = run(
        c,
        {**slots(FakeFetcher("h", reply=pdf)), **slots(parser, cost="metered")},
        url=pdf_url,
        guard=guard,
    )
    assert res.status == "ok" and [r.step for r in guard.asked] == ["docs"]
    assert [c for _, c in guard.spends] == [0.0]


def test_request_opts_reach_the_document_bytes_fetch():
    from frankenweb.engines.base import PageWait

    pdf_url = "https://x.test/a.pdf"
    pdf = EngineReply("ok", 200, pdf_url, "application/pdf", raw=b"%PDF-1.7 x")
    http, parser = FakeFetcher("h", reply=pdf), FakeDocParser("d")
    opts = chains.RequestOpts(wait=PageWait(ms=1))
    runner = chains.Runner(
        full(http=["h"], docs=["d"]), slots(http, parser), MAIN, env={}, converter=CONV
    )
    res = asyncio.run(runner.run(pdf_url, 5, None, opts))
    assert res.step == "docs" and http.opts[0].want == {"raw"}
    assert http.opts[0].wait == PageWait(ms=1)


def test_a_cancelled_paid_call_still_reports_once():
    """spent() sits in a finally: a cancelled call reports an unknown cost, then the
    cancellation goes on."""

    def cancelled(url: str) -> EngineReply:
        raise asyncio.CancelledError

    paid = FakeFetcher("p", reply=cancelled)
    http = FakeFetcher("h", reply=BLOCKED)
    guard = Ledger()
    with pytest.raises(asyncio.CancelledError):
        run(full(http=["h"], paid=["p"]), {**slots(http), **slots(paid, cost="paid")}, guard=guard)
    assert [c for _, c in guard.spends] == [None] and len(guard.asked) == 1


@pytest.mark.parametrize(
    ("ctype", "body"), [("image/png", b"\x89PNG\r\n\x1a\nxx"), ("text/html", b"%PDF-1.7 x")]
)
def test_a_blocked_raw_reply_goes_on_and_is_never_sniffed(ctype, body):
    """503 with binary or document bytes: blocked (R1 maps raw replies), never a stop."""
    http = FakeFetcher("h", reply=EngineReply("blocked", 503, URL, ctype, raw=body))
    br = FakeBrowser("b", reply=ok())
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.status == "ok" and res.step == "browser"
    assert res.tiers_tried[0] == "http: blocked (HTTP 503)"


# ---------------------------------------------------------------- main content


class SelectOnly:
    """A main-content engine with select() alone, as the protocol asks."""

    id, version = "s", "1"

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def health(self) -> Health:
        return Health(True)

    def select(self, html: str, url: str) -> str:
        return "<p>" + "chosen words " * 80 + '<a href="#x">x</a></p>'


def test_a_select_only_engine_plays_main_content():
    from frankenweb.engines.base import MainContent as MainContentRole
    from frankenweb.engines.base import roles_of

    assert isinstance(SelectOnly(), MainContentRole) and roles_of(SelectOnly()) == ["main_content"]
    res = runner(full(http=["h"]), slots(FakeFetcher("h", reply=ok())), SelectOnly())
    assert res.status == "ok" and res.title == "A" and "chosen words" in res.markdown
    assert "<p>" not in res.markdown and f"[x]({URL}#x)" in res.markdown  # converted, B2


def test_the_selection_goes_through_the_converter():
    """select() then the converter: the corpus pipeline of bench/convert (trafilatura+h2m)."""
    res = run(full(http=["h"]), slots(FakeFetcher("h", reply=ok())))
    assert res.title == "A" and "## Part 3" in res.markdown
    assert res.markdown == CONV.convert(MAIN.select(ARTICLE, URL), URL)
    assert chains.page_title("<html><body>no title</body></html>") == ""


def test_without_a_converter_the_selection_stays_html():
    res = runner(
        full(http=["h"]), slots(FakeFetcher("h", reply=ok())), SelectOnly(), converter=None
    )
    assert res.markdown.startswith("<p>chosen words")


@pytest.mark.parametrize("body", [b"12345", "a😀"])
def test_text_fetch_respects_byte_limit(monkeypatch, body):
    from types import SimpleNamespace

    import scrapling.fetchers as sf

    from frankenweb.engines.base import FetchOpts
    from frankenweb.engines.scrapling import HttpEngine

    async def get(url, **kw):
        return SimpleNamespace(status=200, headers={"content-type": "text/html"}, body=body)

    monkeypatch.setattr(sf.AsyncFetcher, "get", staticmethod(get))
    http = HttpEngine(EngineContext("h", "0.5.1"))
    reply = asyncio.run(http.fetch(URL, FetchOpts(max_bytes=4)))
    assert reply.status == "too_large" and not reply.html
    exact = asyncio.run(http.fetch(URL, FetchOpts(max_bytes=5)))
    assert exact.status == "ok" and len(exact.html.encode()) == 5


def test_input_limit_never_escalates_to_paid(monkeypatch):
    monkeypatch.setattr(chains.budget, "MAX_BYTES", 100)
    http, paid = FakeFetcher("h", reply=ok()), FakeFetcher("p", reply=ok())
    guard = AllowAll()
    res = run(
        full(http=["h"], paid=["p"]), {**slots(http), **slots(paid, cost="paid")}, guard=guard
    )
    assert res.status == "error" and res.warnings == [
        "http: error (response size limit)",
        "response size limit",
    ]
    assert not paid.calls and not guard.asked


def test_a_short_page_after_a_browser_shell_stays_partial():
    """The browser saw loading placeholders; a short stealth page is not known to be whole."""
    loading = ok("<html><body><p>Loading...</p><p>Please wait</p></body></html>")
    http, br, st = (
        FakeFetcher("h", reply=BLOCKED),
        FakeBrowser("b", reply=loading),
        FakeBrowser("s", reply=ok(SHORT)),
    )
    res = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, br, st))
    assert res.tiers_tried[1].startswith("browser: shell (loading placeholders")
    assert res.tiers_tried[2] == "stealth: thin (thin page (26 chars))"
    assert res.status == "partial" and res.step == "stealth"
    assert res.warnings[-1] == "short page: no step returned more than this"


def test_inert_template_cannot_trigger_payment() -> None:
    page = (
        "<html><body><p>Welcome to our office. Our new opening hours are Monday to Friday "
        "from 9 am to 6 pm.</p>"
        "<template><script src=/unused.js></script><div id=app></div></template></body></html>"
    )
    http, paid = FakeFetcher("h", reply=ok(page)), FakeFetcher("p", reply=ok())
    guard = Ledger()
    res = run(
        full(http=["h"], paid=["p"]), {**slots(http), **slots(paid, cost="paid")}, guard=guard
    )
    assert guard.asked == [] and paid.calls == []
    assert res.status == "ok" and res.step == "http"


def test_clean_short_http_then_browser_shell_stays_partial_c7() -> None:
    http = FakeFetcher("h", reply=ok(SHORT))
    br = FakeBrowser("b", reply=ok("<body><p>Loading...</p><p>Please wait</p></body>"))
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert [a.outcome for a in res.attempts[:2]] == ["thin", "shell"]
    assert res.step == "http" and res.status == "partial"


@pytest.mark.parametrize("step", ["http", "browser"])
def test_winning_short_final_hash_route_stays_partial(step: str) -> None:
    final = URL + "#/app"
    reply = ok(SHORT.replace("Hello", "Hello again"), final)
    http = FakeFetcher("h", reply=reply if step == "http" else ok(SHORT))
    br = FakeBrowser("b", reply=reply if step == "browser" else ok(SHORT))
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.final_url == final and res.step == step
    assert res.status == "partial"


REDIRECT = (
    '<html><head><meta http-equiv="ReFrEsH" content="0; URL=/new"></head><body>'
    '<p>If you are not redirected automatically, please follow <a href="/new">this link</a>.</p>'
    "</body></html>"
)


def test_immediate_redirect_is_only_a_fallback() -> None:
    http = FakeFetcher("h", reply=ok(REDIRECT))
    stub = run(full(http=["h"]), slots(http))
    assert stub.status == "partial" and stub.tiers_tried[0] == "http: shell (meta refresh redirect)"
    destination = (
        "<html><body><p>Welcome to our office. Our new opening hours are Monday to Friday "
        "from 9 am to 6 pm.</p></body></html>"
    )
    br = FakeBrowser("b", reply=ok(destination, URL + "/new"))
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert len(res.markdown) < len(stub.markdown)
    assert res.step == "browser" and res.final_url == URL + "/new"
    assert "Welcome to our office" in res.markdown and "redirected" not in res.markdown


def test_a_short_render_on_a_hash_route_stays_partial_h1():
    """A hash route is a script app by definition: a short render may have come too early."""
    http, br = FakeFetcher("h", reply=ok(SHORT)), FakeBrowser("b", reply=ok(SHORT))
    res = run(full(http=["h"], browser=["b"]), slots(http, br), url="https://x.test/#/app")
    assert http.calls == [] and res.tiers_tried[0].startswith("http: skipped (a hash route")
    assert res.status == "partial" and res.step == "browser"
    assert res.warnings[-1] == "short page: no step returned more than this"
    # A full render on a hash route is ok.
    res = run(
        full(http=["h"], browser=["b"]),
        slots(http, FakeBrowser("b", reply=ok())),
        url="https://x.test/#/app",
    )
    assert res.status == "ok" and res.step == "browser"


def test_a_short_render_after_an_http_block_is_partial_h2() -> None:
    """Ruled: the 403 says this site blocks us, so a short render may be a block page the
    challenge markers miss. Without a stealth engine to do better it stays partial."""
    http, br = FakeFetcher("h", reply=BLOCKED), FakeBrowser("b", reply=ok(SHORT))
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.tiers_tried[0] == "http: blocked (HTTP 403)"
    assert res.status == "partial" and res.step == "browser"
    assert res.warnings[-1] == "short page: no step returned more than this"


SOFT_BLOCKS = {
    "s1": "<html><body><p>Press &amp; Hold to confirm you are a human (and not a bot).</p>"
    "<script src=/px.js></script></body></html>",
    "s2": "<html><body><h1>Request blocked.</h1><p>We can't connect to the server for this "
    "app or website at this time.</p></body></html>",
    "s3": "<html><body><h1>Too many requests</h1><p>Please try again in a few minutes.</p>"
    "</body></html>",
}


@pytest.mark.parametrize("key", sorted(SOFT_BLOCKS))
def test_a_soft_block_stub_after_a_403_is_partial_r3(key: str) -> None:
    stub = SOFT_BLOCKS[key]
    http, br = FakeFetcher("h", reply=BLOCKED), FakeBrowser("b", reply=ok(stub))
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.tiers_tried[1].startswith("browser: thin (")
    assert res.status == "partial" and res.step == "browser"
    # A stealth engine that returns the real page wins, ok.
    st = FakeBrowser("s", reply=ok())
    res = run(full(http=["h"], browser=["b"], stealth=["s"]), slots(http, br, st))
    assert res.status == "ok" and res.step == "stealth"


def test_an_error_after_the_short_page_does_not_make_it_partial() -> None:
    """after_block looks at blocks before the short page won, not after: a later engine
    error must not turn a whole short page partial."""
    http, br = FakeFetcher("h", reply=ok(SHORT)), FakeBrowser("b", reply=RuntimeError("boom"))
    res = run(full(http=["h"], browser=["b"]), slots(http, br))
    assert res.tiers_tried[1] == "browser: error (RuntimeError)"
    assert res.status == "ok" and res.step == "http"


def test_a_short_render_on_a_hash_route_without_an_http_step_stays_partial_r5() -> None:
    d = doc(steps={**BASE["steps"], "browser": ["b"]})
    d["chain"] = {**d["chain"], "default": {"steps": ["browser", "paid"], "min_chars": 400}}
    br = FakeBrowser("b", reply=ok(SHORT))
    res = run(chains.parse(d), slots(br), url="https://x.test/#/app")
    assert res.tiers_tried[0] == "browser: thin (thin page (26 chars))"
    assert res.status == "partial" and res.step == "browser"
    # The same chain on a plain URL: the short render is the page.
    res = run(chains.parse(d), slots(br), url="https://x.test/app")
    assert res.status == "ok" and res.step == "browser"


@pytest.mark.parametrize("kind", ["bytes", "multibyte", "raw", "document"])
def test_http_limit_never_asks_for_paid_fallback(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from types import SimpleNamespace

    import scrapling.fetchers as sf

    from frankenweb.engines.base import FetchOpts
    from frankenweb.engines.scrapling import HttpEngine

    limit = FetchOpts().max_bytes
    # Allocate once per test, not per worker during collection.
    body = "é" * (limit // 2 + 1) if kind == "multibyte" else b"x" * (limit + 1)
    ctype = "application/pdf" if kind in ("raw", "document") else "text/html"
    calls = []

    async def get(url: str, **kw: object) -> SimpleNamespace:
        calls.append(url)
        return SimpleNamespace(status=200, headers={"content-type": ctype}, body=body)

    monkeypatch.setattr(sf.AsyncFetcher, "get", staticmethod(get))
    http = HttpEngine(EngineContext("h", "0.5.1"))
    paid = FakeFetcher("p", reply=ok())
    parser = FakeDocParser("d")
    ledger = Ledger()
    url = URL + ".pdf" if kind == "document" else URL
    res = run(
        full(http=["h"], docs=["d"], paid=["p"]),
        {**slots(http, parser), **slots(paid, cost="paid")},
        url=url,
        guard=ledger,
    )
    assert calls == [url] and not parser.seen
    assert not ledger.asked and not ledger.spends and not paid.calls
    assert res.status == "error" and res.tiers_tried == ["http: error (response size limit)"]
    assert res.warnings == ["http: error (response size limit)", "response size limit"]


@pytest.mark.parametrize("url", [URL, URL + ".pdf"])
def test_oversized_raw_reply_stops_before_metered_parser(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    # An engine can return ok without enforcing the byte limit itself.
    raw = b"%PDF-1.7 oversized"
    monkeypatch.setattr(chains.budget, "MAX_BYTES", len(raw) - 1)
    http = FakeFetcher("h", reply=EngineReply("ok", 200, url, "application/pdf", raw=raw))
    parser, paid, ledger = FakeDocParser("d"), FakeFetcher("p", reply=ok()), Ledger()
    res = run(
        full(http=["h"], docs=["d"], paid=["p"]),
        {**slots(http), **slots(parser, cost="metered"), **slots(paid, cost="paid")},
        url=url,
        guard=ledger,
    )
    assert http.calls == [url]
    assert not ledger.asked and not ledger.spends and not parser.calls and not paid.calls
    assert res.status == "error" and res.tiers_tried == ["http: error (response size limit)"]
    assert res.warnings == ["http: error (response size limit)", "response size limit"]


def test_size_limit_keeps_earlier_partial_page() -> None:
    http = FakeFetcher("h", reply=ok(SHORT))
    browser = FakeBrowser("b", reply=EngineReply("too_large", 200, URL))
    paid = FakeFetcher("p", reply=ok())
    ledger = Ledger()
    res = run(
        full(http=["h"], browser=["b"], paid=["p"]),
        {**slots(http, browser), **slots(paid, cost="paid")},
        guard=ledger,
    )
    assert res.status == "partial" and res.step == "http" and "Hello" in res.markdown
    assert res.warnings == ["response size limit"]
    assert not ledger.asked and not ledger.spends and not paid.calls


def test_converter_without_selector_uses_the_whole_page() -> None:
    html = ARTICLE.replace("</article>", '<a href="more">More details</a></article>')
    http = FakeFetcher("h", reply=ok(html))
    paid = FakeFetcher("p", reply=ok())
    ledger = Ledger()
    runner = chains.Runner(
        full(http=["h"], paid=["p"]),
        {**slots(http), **slots(paid, cost="paid")},
        None,
        guard=ledger,
        converter=CONV,
    )
    res = asyncio.run(runner.run(URL))
    assert res.step == "http" and res.status == "ok" and res.title == "A"
    assert res.markdown == CONV.convert_page(html, URL)
    assert "Part 3" in res.markdown
    (links,) = res.blocks
    assert links.type == "links" and links.items[0].href == "https://x.test/more"
    assert not paid.calls and not ledger.asked and not ledger.spends
    assert chains.convert_blocks(ok(html), None, None) == ("", "", html, [])
