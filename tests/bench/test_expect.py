"""bench/convert/expect.toml against the fixtures: every string is where it claims to be."""

import pytest
from fixtures import HEADLINE, STRESS, load_corpus, load_expect, load_pages
from score import main_region, squash

EXPECT = load_expect()
PAGES = {p.id: p for p in load_pages()}


def test_pages_are_corpus_cases_with_full_html_fixtures() -> None:
    corpus = load_corpus()
    for case_id in HEADLINE + STRESS:
        case = corpus[case_id]
        assert not case.get("live_only")
        assert case["fixture"]["replay"] == ("route-data" if case_id in STRESS else "full")
    assert set(EXPECT) == set(HEADLINE)


@pytest.mark.parametrize("case_id", HEADLINE)
def test_main_element_found(case_id: str) -> None:
    region = main_region(PAGES[case_id].html, EXPECT[case_id]["main"])
    assert region.found
    assert region.inside


@pytest.mark.parametrize("case_id", HEADLINE)
def test_content_strings_inside_their_structure(case_id: str) -> None:
    """tables, lists and code strings sit in a <table>, <li> or <pre> of the main element."""
    spec = EXPECT[case_id]
    region = main_region(PAGES[case_id].html, spec["main"])
    for key in ("tables", "lists", "code"):
        for s in spec.get(key, []):
            assert squash(s) in region.within[key], f"{key} {s!r} not in a {key} element"


@pytest.mark.parametrize("case_id", HEADLINE)
def test_boilerplate_strings_outside_main_only(case_id: str) -> None:
    spec = EXPECT[case_id]
    region = main_region(PAGES[case_id].html, spec["main"])
    for s in spec.get("boilerplate", []):
        assert s in region.outside, f"{s!r} is not on the page"
        assert s not in region.inside, f"{s!r} is inside the main element"


def test_titles_read() -> None:
    assert PAGES["example-domain"].title == "Example Domain"
    assert PAGES["python-docs-asyncio-task"].title.startswith("Coroutines and tasks")
