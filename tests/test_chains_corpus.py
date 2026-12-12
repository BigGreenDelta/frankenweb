"""The chain and judge against the corpus: step names, and every offline fixture replayed.

Each case with a fixture is replayed through the repo chains.toml, with the recorded
answer as the http step and fakes for the other steps. The paid fake answers with a
good page, so a single call to it would change the result: it must never run.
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
from frankenweb.engines.trafilatura import MainContent

REPO = Path(__file__).resolve().parents[1]
CORPUS = tomllib.loads((REPO / "corpus" / "corpus.toml").read_text())
BASE = tomllib.loads((REPO / "chains.toml").read_text())
FIXTURES = REPO / "corpus" / "fixtures"
CASES = {c["id"]: c for c in CORPUS["case"]}
REPLAYED = sorted(i for i in CASES if (FIXTURES / i / "manifest.json").is_file())
MAIN = MainContent(EngineContext("trafilatura", "2.3.1"))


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


def replay(case_id: str):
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
    res = asyncio.run(chains.Runner(c, engines, MAIN, env={}).run(CASES[case_id]["url"], 5))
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
    assert "https://docs.python.org/3/library/asyncio-task.html#coroutines" in links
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

    async def allow(self, url: str, step: str, engine_id: str, cost: str) -> chains.Decision:
        self.asked.append(engine_id)
        return chains.Decision(True)


@pytest.mark.parametrize("case_id", REPLAYED)
def test_replayed_case_on_the_shipped_chains(case_id):
    """The repo chains.toml as it deploys: only the http step has an engine (the replay)."""
    case = CASES[case_id]
    exp = case["expect"]
    d = copy.deepcopy(BASE)
    d["steps"]["http"] = "http-replay"
    guard = Recording()
    runner = chains.Runner(
        chains.parse(d), {"http-replay": chains.Slot(Replay(case_id), "free")}, MAIN, guard, env={}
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
