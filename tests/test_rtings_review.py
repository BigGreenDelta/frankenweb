"""A filled-in RTINGS review page: made-up product, numbers and text, the site's structure."""

import asyncio

import pytest
from test_extraction import _core

from frankenweb import chains
from frankenweb.chains import ChainResult, RequestOpts
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.envelope.types import Envelope, Table
from frankenweb.extraction import Intent
from frankenweb.paths import Paths, resolve
from frankenweb.routes.rtings import read_review

URL = "https://www.rtings.com/kettle/reviews/example/one"
TIP = '<div class="simple_tooltip"><div class="simple_tooltip-icon i-help"></div><!----></div>'
PRICE = '<a class="price_box" href="https://shop.test/x"><div>SEE PRICE</div> Shop.test</a>'
LOADING = '<div class="product_vue_page-loading_container"></div>'
TRACK = '<div class="bookmarks_controls"><p>Track</p></div>'


def score(value: str) -> str:
    return f'<div class="score_box"><span class="score_box-value">{value}</span></div>'


def row(name: str, value: str, top: str = "") -> str:
    return (
        f'<div class="scorecard-row {top}">{score(value)}'
        f'<div class="scorecard-row-name t-card-title"><span>{name} </span>{TIP}</div></div>'
    )


def value(label: str, result: str, kind: str = "is-word") -> str:
    name = f'<span class="test_value-label">{label}{TIP}</span>' if label else "<!---->"
    return (
        f'<div class="test_value {kind}">{name}<!---->'
        f'<span class="test_result_value e-test_result ld-paywall">{result}</span></div>'
    )


def group(name: str, mark: str, body: str, text: str) -> str:
    return (
        '<div class="test_group"><a class="e-anchor" id="test_1"></a>'
        f'<div class="test_group-header">{score(mark) if mark else "<!---->"}'
        f'<span><span class="t-card-title">{name}</span>{TIP}</span>'
        f'<button>Hide</button></div><div class="test_group-body">{body}'
        f'<div class="test_group-description e-rich_content">{text}</div>'
        '<div class="test_group-footer"><a href="/learn">Learn about it</a></div></div></div>'
    )


def section(title: str, body: str) -> str:
    head = f'<h2 class="e-page_section_title t-h3">{title}</h2>' if title else ""
    return f'<div class="product_vue_page-section">{head}<a class="e-anchor"></a>{body}</div>'


HERO = (
    '<div class="product_vue_page-header"><h1 class="e-page_title"><span>Example One</span> '
    "<span>Kettle Review</span></h1>"
    '<div class="product_vue_page-hero-author"><span>By <a href="/a">A. Writer</a></span></div>'
    '<span class="product_vue_page-hero-update"><div>Reviewed Jan 01, 2020</div>'
    "<div>Test bench update Jan 02, 2020</div></span>"
    f'<div class="product_vue_page-hero-methodology"><span>Tested using</span> v9.9{TIP}</div>'
    '<div class="featured_item"><span class="featured_item-label">Cordless</span>'
    f'{TIP}<span class="featured_item-text">Yes</span></div>'
    f'<div class="scorecard">{row("Tea", "6.1", "is-top")}{row("Soup & Rice", "4.2")}{PRICE}</div>'
    "<button>GIFT THIS REVIEW</button></div>"
)
INTRO = section(
    "", '<div class="e-rich_content"><p>An invented kettle with a long spout.</p></div>'
)
VERDICT = section(
    "Our Verdict",
    '<div class="usage_card"><div class="usage_card-summary">'
    f'{score("6.1")}<div class="usage_card-summary-name t-card-title">Tea </div>'
    '<div class="usage_card-summary-text"><div class="e-rich_content"><p>Fine for tea.</p></div>'
    '<div class="usage_card-summary-group"><div class="usage_card-summary-group-name">Pros</div>'
    '<ul><li class="e-rich_content"><div>Boils water.</div></li></ul></div>'
    '<div class="usage_card-summary-group"><div class="usage_card-summary-group-name">Cons</div>'
    '<ul><li class="e-rich_content"><div><p>Hums a tune.</p></div></li></ul></div></div>'
    f'<div class="usage_card-summary-footer">{PRICE}</div></div>'
    '<div class="usage_card-usages">Usage chart</div></div>',
)
TESTS = section(
    "Test Results",
    '<div class="product_vue_page-section-filters">Sort: RATINGS</div><div>'
    '<div class="product_vue_page-category"><div>Heating</div></div>'
    '<div class="test_group-section_bar"><span>2 tests</span></div>'
    + group(
        "Boiling",
        "7.3",
        '<div class="test_value is-picture"><span class="test_value-label">Boiling Picture</span>'
        '<div class="test_result_picture"><img src="/x.jpg"></div></div>'
        + value("Time | Full", "3 min", "is-number")
        + value("Auto Off", "No"),
        '<p>Slower than the <a href="/kettle/reviews/example/two">Example Two</a>.</p>',
    )
    + group("In The Box", "", value("", "<ul><li>Lid</li><li>Base</li></ul>", "is-freeform"), "")
    + "</div>",
)
COMPARE = section(
    "Popular Kettle Comparisons",
    f'<div class="card_compare"><div class="card_compare-header">'
    f'<span class="t-card-title">Example Two</span>{TRACK}</div>{PRICE}'
    '<div class="card_compare-content e-rich_content"><p>Two is quieter than One.</p></div>'
    '<div class="card_compare-footer"><a href="/c">compare side-by-side</a></div></div>',
)
NOISE = (
    section("", '<ol class="recommendation_tags"><li>Recommended in: Kettles</li></ol>'),
    '<div class="trust_component"><p>How we test kettles</p></div>',
    section("Video", '<div class="simple_video"></div>'),
    section("", '<div class="product_page_prices"><h2>Check Price</h2><p>Red SEARCH</p></div>'),
    section(
        "",
        '<div class="product_page_retailers_section"><table><tr><td>Shop</td></tr></table></div>',
    ),
    section("", '<div class="newsletter_section"><p>SIGN UP for news</p></div>'),
    '<div class="advertisement"><p>Buy a spoon</p></div>',
)
UPDATES = section(
    "Changelog",
    '<ol><li><a href="/d/1" aria-label="Talk"><div class="t-icon"></div></a>'
    "<span>Updated Jan 02, 2020: </span><span>New test bench.</span></li></ol><div>Show more</div>",
)


def shown(line: str, attributes: str = "") -> str:
    return (
        f'<div class="insider_notice" {attributes}>'
        f'<span data-node="insider_status_text">{line}</span>'
        '<a href="/join">Become a member</a></div>'
    )


LEFT = shown("Kettle club: 17 free reviews left")
FULL = (
    HERO
    + '<div class="product_vue_page-toc"><ol><li>Intro</li></ol></div>'
    + f'<div class="product_vue_page-content">{INTRO}{"".join(NOISE)}{VERDICT}{UPDATES}'
    + f"{COMPARE}{TESTS}</div>"
)


def page(box: str, notice: str = LEFT) -> str:
    return (
        '<html><head><title>Example One | Site</title><script type="application/ld+json">'
        '{"@context":"https://schema.org","@type":"WebPage","isAccessibleForFree":false}</script>'
        '</head><body><div class="menu"><a href="/kettle">Kettles</a> LOGIN</div>'
        f'<div data-vue="ProductVuePage">{box}</div>'
        '<div data-vue="Discussion"><p>A visitor says that their own kettle broke after a week, '
        f"and asks other visitors whether that is normal.</p></div>{notice}</body></html>"
    )


def read(paths: Paths, html: str, intent: Intent | None = None) -> tuple[Envelope, ChainResult]:
    reply = EngineReply("ok", 200, URL, "text/html", html=html)
    http = FakeFetcher("scrapling-http", reply=reply)
    stealth = FakeFetcher("patchright-stealth", reply=reply)
    core, _ = _core(paths, http, stealth)
    core.chains = chains.load(resolve(), use_local=False, env={})
    got = asyncio.run(core.fetch_envelope(URL, opts=RequestOpts(intent=intent)))
    assert http.calls == [URL] and not stealth.calls
    return got


@pytest.mark.parametrize("intent", [None, Intent("article")], ids=["plain", "article"])
def test_review_reads_in_page_order_without_page_furniture(
    paths: Paths, intent: Intent | None
) -> None:
    env, _ = read(paths, page(FULL), intent)
    assert env.status == "ok" and env.title == "Example One Kettle Review"
    assert env.warnings == ["RTINGS: Kettle club: 17 free reviews left"]
    assert (
        env.markdown
        == """\
# Example One Kettle Review

By A. Writer

Reviewed Jan 01, 2020

Test bench update Jan 02, 2020

Tested using v9.9

- Cordless: Yes

## Scores (out of 10)

Main score: 6.1 (Tea)

| Use         | Score |
| ----------- | ----- |
| Tea         | 6.1   |
| Soup & Rice | 4.2   |

An invented kettle with a long spout.

## Our Verdict

### Tea: 6.1

Fine for tea.

Pros:

- Boils water.

Cons:

- Hums a tune.

## Changelog

1. Updated Jan 02, 2020: New test bench.

## Popular Kettle Comparisons

### Example Two

Two is quieter than One.

## Test Results

### Heating

#### Boiling: 7.3

| Boiling      | Result |
| ------------ | ------ |
| Time \\| Full | 3 min  |
| Auto Off     | No     |

Slower than the [Example Two](https://www.rtings.com/kettle/reviews/example/two).

#### In The Box

- Lid
- Base
"""
    )
    tables = [block for block in env.blocks if isinstance(block, Table)]
    assert [(table.columns, table.rows) for table in tables] == [
        (["Use", "Score"], [["Tea", "6.1"], ["Soup & Rice", "4.2"]]),
        (["Boiling", "Result"], [["Time | Full", "3 min"], ["Auto Off", "No"]]),
    ]


@pytest.mark.parametrize(
    ("box", "reason", "kept"),
    [
        (
            HERO + f'<div class="product_vue_page-content">{INTRO}{VERDICT}'
            f"{section('Test Results', LOADING)}</div>",
            "the test results of the review",
            "Fine for tea.",
        ),
        (
            HERO + f'<div class="product_vue_page-content">{INTRO}'
            f"{section('Popular Kettle Comparisons', LOADING)}{TESTS}</div>",
            "a part of the review was still loading",
            "| Auto Off     | No     |",
        ),
        ("\n", "the review is filled in by script", "A visitor says"),
    ],
    ids=["no-tests-yet", "part-loading", "menu-and-comments-only"],
)
def test_half_filled_review_is_partial_and_loads_nothing_more(
    paths: Paths, box: str, reason: str, kept: str
) -> None:
    env, _ = read(paths, page(box))
    assert env.status == "partial" and kept in env.markdown
    assert sum(w.startswith("Incomplete page: ") and reason in w for w in env.warnings) == 1
    assert "## Popular" not in env.markdown and "## Test Results\n\n## " not in env.markdown


@pytest.mark.parametrize(
    "missing", ["product_vue_page-content", "test_group", "test_value-label", "scorecard-row-name"]
)
def test_missing_table_data_is_partial(paths: Paths, missing: str) -> None:
    env, _ = read(paths, page(FULL.replace(missing, "changed")))
    assert env.status == "partial"
    reason = "scores" if missing == "scorecard-row-name" else "test results"
    assert any(reason in warning for warning in env.warnings)


LONG_NOTICE = (
    '<div class="insider_notice"><p>You have used all of the free pages that come with a guest '
    "visit this month. Join the club to go on.</p>"
    '<a href="/join">Become a member</a></div>'
)


@pytest.mark.parametrize("notice", [LEFT, LONG_NOTICE], ids=["short", "long"])
def test_discussion_cannot_hide_a_membership_wall(paths: Paths, notice: str) -> None:
    env, _ = read(paths, page(notice, ""))
    assert env.status == "blocked" and "membership required" in env.warnings


def test_notice_in_place_of_the_review_is_blocked(paths: Paths) -> None:
    html = page("", LEFT).replace("<p>A visitor says", "<p hidden>A visitor says")
    env, result = read(paths, html)
    assert env.status == "blocked" and not env.markdown
    assert "membership required" in env.warnings
    assert result.extraction is not None and result.extraction.page.kind == "access_barrier"


@pytest.mark.parametrize(
    "notice",
    [
        "",
        shown("Kettle club: 17 free reviews left", 'style="display: none"'),
        shown("Kettle club: 17 free reviews left").replace("insider_notice", "x is-hidden"),
        shown("Kettle club: 17 free reviews left", "hidden"),
        shown("Welcome back"),
    ],
    ids=["none", "undisplayed", "hidden", "hidden-attribute", "other-text"],
)
def test_free_reviews_are_named_only_when_the_page_shows_them(notice: str) -> None:
    review = read_review(page(FULL, notice), URL)
    assert review and review.free_left == "" and review.unread == ""


@pytest.mark.parametrize(
    "url",
    [
        "https://www.rtings.com/kettle",
        "https://www.rtings.com/vacuum/reviews/best/cordless",
        "https://www.rtings.com/kettle/reviews/best/cheap/extra",
        "https://example.test/kettle/reviews/example/one",
    ],
)
def test_other_pages_are_left_alone(url: str) -> None:
    assert read_review(page(FULL), url) is None


@pytest.mark.parametrize("html", ["", "<p>Text</p>", page(""), page("<p>Other layout</p>")])
def test_a_page_without_a_filled_review_is_left_alone(html: str) -> None:
    assert read_review(html, URL) is None
