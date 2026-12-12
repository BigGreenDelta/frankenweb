"""The core's own HTML to Markdown path, scored like a bake-off candidate.

frankenweb.envelope.convert (trafilatura select, nested <pre> flattened,
html-to-markdown, link-loss fallback) runs over the same corpus pages with the
same scorer as bench/convert. Every column must be at least as good as the
bake-off's trafilatura+h2m row in results.json: the pipeline it chose.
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
        assert got.groups[group][0] >= passed, (group, got.groups[group], (passed, total))


def test_core_numbers(scored) -> None:
    """The numbers the PR reports. The link-loss fallback lifts the listing page."""
    pages, got = scored
    assert sum(s.links_kept for s in pages) >= 1059
    assert sum(s.links_main for s in pages) == 1332
    assert (got.corpus_passed, got.corpus_total) == (27, 27)
    assert got.corpus_strict == 27 and round(got.links_kept, 2) == 0.65
    assert (got.pages_ok, got.stress_ok) == (10, 3)
    assert got.groups["boilerplate"] == (21, 23)
    assert got.groups["b2"] == (1, 1)


def test_only_the_listing_page_takes_the_whole_page_path(scored) -> None:
    whole = [
        p.id
        for p in fixtures.load_pages()
        if convert.html_to_markdown(p.html, p.url, MAIN, CONV).whole_page
    ]
    assert whole == ["hn-front"]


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
