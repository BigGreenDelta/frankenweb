"""An Amazon product page without an offer, and a membership notice in place of an article."""

import asyncio

import pytest
from test_extraction import _core

from frankenweb import chains
from frankenweb.chains import RequestOpts
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.extraction import Intent, inspect_html
from frankenweb.paths import Paths, resolve
from frankenweb.routes import product_facts

AMAZON = "https://www.amazon.co.uk/dp/B000000000"
CODE = (
    '<script>P.when("A").execute("assets", function(A){ var price = "£1.00"; });</script>'
    "<style>.offer { color: red }</style><template>Template £2.00</template>"
)
SEE_ALL = (
    '<div id="buybox"><span id="buybox-see-all-buying-choices">'
    '<a href="/offers"> See All Buying Options </a></span></div>'
)


def amazon(body: str) -> dict[str, str]:
    html = (
        '<html><body><span id="productTitle">Example vacuum</span>'
        f'<span id="acrPopover" title="4.2 out of 5 stars"></span>{body}</body></html>'
    )
    return product_facts.facts(html, AMAZON)


def test_no_featured_offer_is_said_and_script_text_never_shows() -> None:
    found = amazon(f'<div id="availability">{CODE}<span></span></div>{SEE_ALL}')
    assert found["Availability"].startswith('No featured offer. The page shows "See All Buying')
    assert found["Price"] == "no price shown"
    assert not any(word in str(found) for word in ("P.when", "color: red", "Template"))
    block = product_facts.block(found)
    assert block.price is None and block.availability == found["Availability"]


def test_unavailable_product_keeps_its_shown_text() -> None:
    found = amazon(f'<div id="availability">{CODE}<span>Currently unavailable.</span></div>')
    assert found["Availability"] == "Currently unavailable."
    assert found["Price"] == "no price shown"


@pytest.mark.parametrize(
    ("element", "label"),
    [
        ('<div id="availability">{}In stock</div>', "Availability"),
        ('<div id="deliveryBlockMessage">{}FREE delivery Monday</div>', "Delivery"),
        ('<a id="sellerProfileTriggerId">{}Example shop</a>', "Seller"),
        ('<div id="priceblock_ourprice">{}£9.99</div>', "Price"),
    ],
)
def test_code_inside_a_fact_is_dropped(element: str, label: str) -> None:
    value = amazon(element.format(CODE) + SEE_ALL)[label]
    assert value in {"In stock", "FREE delivery Monday", "Example shop", "£9.99"}


def test_priced_page_keeps_its_price() -> None:
    found = amazon(f'<div id="priceblock_ourprice">£9.99</div>{SEE_ALL}')
    assert found["Price"] == "£9.99" and "Availability" not in found


def test_page_with_no_sign_of_either_claims_nothing() -> None:
    assert "Price" not in amazon('<div id="availability">In stock</div>')


PAYWALLED = (
    '<script type="application/ld+json">{"@type": "WebSite", "hasPart": '
    '{"@type": "WebPageElement", "isAccessibleForFree": false}}</script>'
)
NOTICE = (
    "<div>Supported by you via membership.</div>"
    "<div>To access unlimited full product reviews, <span>Become a member</span></div>"
)
PROSE = "<p>" + "The motor held its suction through the whole carpet test run. " * 3 + "</p>"


def page(head: str, body: str) -> str:
    return f"<html><head><title>Example review</title>{head}</head><body>{body}</body></html>"


def test_page_keeps_subscription_notice(paths: Paths) -> None:
    url = "https://example.test/reviews/one"
    html = page(PAYWALLED, "<h1>Vacuum review</h1>" + NOTICE)
    reply = EngineReply("ok", 200, url, "text/html", html=html)
    core, _ = _core(paths, FakeFetcher("http", reply=reply))
    env, _ = asyncio.run(core.fetch_envelope(url))
    assert "Vacuum review" in env.markdown
    assert "To access unlimited full product reviews" in env.markdown
    assert "Become a member" in env.markdown


RTINGS = "https://www.rtings.com/vacuum/reviews/example/one"
MENU = (
    '<div class="menu">' + '<a href="/vacuum/tools/table">Compare results</a> ' * 30 + "</div>"
    f'<div class="insider_notice is-hidden">{NOTICE}</div>'
)


def review(box: str) -> str:
    return page(PAYWALLED, f'{MENU}<div data-vue="ProductVuePage" data-props="{{}}">{box}</div>')


@pytest.mark.parametrize("intent", [None, Intent("article")], ids=["plain", "article"])
def test_unfilled_review_is_partial_and_loads_nothing_more(
    paths: Paths, intent: Intent | None
) -> None:
    reply = EngineReply("ok", 200, RTINGS, "text/html", html=review("\n  "))
    http = FakeFetcher("scrapling-http", reply=reply)
    stealth = FakeFetcher("patchright-stealth", reply=reply)
    core, _ = _core(paths, http, stealth)
    core.chains = chains.load(resolve(), use_local=False, env={})
    env, _ = asyncio.run(core.fetch_envelope(RTINGS, opts=RequestOpts(intent=intent)))
    assert env.status == "partial" and env.markdown
    assert any("filled in by script" in warning for warning in env.warnings)
    assert http.calls == [RTINGS] and not stealth.calls


@pytest.mark.parametrize(
    ("url", "box"),
    [
        (RTINGS, PROSE),
        (RTINGS, "<div>Measured result.</div>"),
        ("https://www.rtings.com/vacuum", ""),
        ("https://www.rtings.com/vacuum/tools/table", ""),
        ("https://www.rtings.com/vacuum/reviews", ""),
        ("https://example.test/vacuum/reviews/example/one", ""),
    ],
    ids=["filled", "filled-in-divs", "silo", "table-tool", "review-list", "other-site"],
)
def test_other_pages_are_not_called_unread(url: str, box: str) -> None:
    assert not inspect_html(review(box), url, Intent()).unread
