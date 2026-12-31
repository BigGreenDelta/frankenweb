"""The core's own HTML to Markdown path, scored like a bake-off candidate.

Keep the original content and structure checks. The structural reader keeps
two extra controls that the source puts inside its main landmark.
"""

import json
from dataclasses import replace
from pathlib import Path

import fixtures
import pytest
import score

from frankenweb.engines.base import EngineContext
from frankenweb.engines.html_to_markdown import Converter
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope import convert

BENCH = Path(__file__).resolve().parents[2] / "bench" / "convert"
CHOSEN = "trafilatura+h2m"
MAIN = MainContent(EngineContext("trafilatura", "2.4.0"))
CONV = Converter(EngineContext("html-to-markdown", "4.0.3"))


@pytest.fixture(scope="module")
def scored() -> tuple[list[score.PageScore], score.Summary]:
    pages = fixtures.load_pages()
    scores = []
    for p in pages:
        # Score the title the core would actually send in its front matter.
        result = convert.html_to_markdown(p.html, p.url, MAIN, CONV)
        scores.append(score.score_page(replace(p, title=result.title), result.markdown))
    return scores, score.summarise("core", scores, {})


def baseline() -> dict:
    data = json.loads((BENCH / "results.json").read_text())
    return data["pipelines"][CHOSEN]["summary"]


def test_core_is_at_least_as_good_as_the_bake_off_choice(scored) -> None:
    _, got = scored
    want = baseline()
    assert got.corpus_total == want["corpus_total"]
    assert got.corpus_passed >= want["corpus_passed"]
    assert got.corpus_strict >= want["corpus_strict"]
    assert got.pages_ok >= want["pages_ok"]
    assert got.stress_ok >= want["stress_ok"]
    assert got.links_kept >= want["links_kept"]
    for group, (passed, total) in want["groups"].items():
        assert got.groups[group][1] == total, group
        if group != "boilerplate":  # Exact exceptions checked below.
            assert got.groups[group][0] >= passed, (group, got.groups[group], (passed, total))


def test_core_numbers(scored) -> None:
    """Only the unmarked footer and the controls inside main survive."""
    pages, got = scored
    assert sum(s.links_kept for s in pages) >= 1059
    assert sum(s.links_main for s in pages) == 1332
    assert (got.corpus_passed, got.corpus_total) == (27, 27)
    assert got.corpus_strict == 27 and round(got.links_kept, 2) >= 0.96
    assert (got.pages_ok, got.stress_ok) == (10, 3)
    assert {
        (page.id, check.name)
        for page in pages
        for check in page.group("boilerplate")
        if not check.passed
    } == {
        ("arxiv-abstract", "no boilerplate 'Disable MathJax'"),
        ("arxiv-abstract", "no boilerplate 'Which authors of this paper are endorsers'"),
        ("hn-front", "no boilerplate 'Guidelines'"),
        ("hn-front", "no boilerplate 'Apply to YC'"),
    }
    assert got.groups["b2"] == (1, 1)


def test_no_page_needs_a_link_loss_retry(scored) -> None:
    whole = [
        p.id
        for p in fixtures.load_pages()
        if convert.html_to_markdown(p.html, p.url, MAIN, CONV).whole_page
    ]
    assert not whole


def test_corpus_block_expectations_hold() -> None:
    """[case.expect] blocks of type links and table, on the pages the bench scores."""
    checked = 0
    for p in fixtures.load_pages():
        got = convert.html_to_markdown(p.html, p.url, MAIN, CONV).blocks
        for want in p.expect.get("blocks", []):
            if want["type"] == "links" and "min_items" in want:
                items = [i for blk in got if blk.type == "links" for i in blk.items]
                assert len(items) >= want["min_items"], p.id
                checked += 1
            elif want["type"] == "table" and "min_count" in want:
                assert sum(blk.type == "table" for blk in got) >= want["min_count"], p.id
                checked += 1
    assert checked == 2  # wikipedia-article and hn-front
