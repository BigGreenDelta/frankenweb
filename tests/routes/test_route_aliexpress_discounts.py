"""Coins and coupons in the signed-in AliExpress price (scrubbed live data, 2026-12-25).

discounts-live.json holds the COUPON_BLOCK_PC and PRICE_EXTEND modules of two
signed-in item pages and two signed-in search cards, cut down to the fields read."""

import json

import pytest
from routefakes import HERE, Store
from test_route_aliexpress import COOKIES, A, Browser, all_prices, page, pdp_capture, recorded, run
from test_route_aliexpress_search import URL, page_with
from test_route_aliexpress_search import run as run_search

from frankenweb.engines.base import EngineReply
from frankenweb.envelope.types import ProductFacts, Table
from frankenweb.routes import aliexpress as ae
from frankenweb.routes import aliexpress_search as search
from frankenweb.routes.base import Session

LIVE = json.loads((HERE / "aliexpress" / "discounts-live.json").read_text())
CABLE = "1005006505041416"


def with_live(pid: str, base: str = A) -> dict:
    """A recorded pdp answer with the live page's coupon and coins modules."""
    answer = recorded(base)["pdp"]
    result = answer["data"]["result"]
    for name in ("COUPON_BLOCK_PC", "PRICE_EXTEND"):
        result[name] = LIVE[pid][name]
    return answer


def item(pid: str) -> dict:
    return ae.item_data(ae.pdp_result(with_live(pid)) or {}, A)


def test_live_modules_are_read_as_the_page_states_them() -> None:
    found = item(A)["discounts"]
    assert found == {
        "offers": [
            {
                "text": "£0.72 off over £0.72",
                "kind": "store coupon",
                "amount": 0.72,
                "min_spend": 0.72,
            }
        ],
        "coins": {"text": "Extra 5% off with coins", "percent": 5.0},
    }
    cable = item(CABLE)["discounts"]
    assert cable["offers"] == [
        {
            "text": "Buy 3 pieces get 4% off",
            "kind": "multi-buy discount",
            "min_pieces": 3,
            "percent": 4.0,
        }
    ]
    assert cable["coins"]["percent"] == 2.0


def test_signed_in_sheet_shows_the_price_after_coins_and_coupons() -> None:
    data = item(A)
    md = ae.item_markdown(data, "u", session=ae.LOGGED_IN)
    line = next(x for x in md.splitlines() if "after coins and coupons" in x)
    # 128.39 - 0.72 store coupon = 127.67; 5% coins = 6.38; 121.29.
    assert line == (
        "- **Price after coins and coupons:** £121.29 for one piece: £128.39 "
        'minus £0.72 store coupon "£0.72 off over £0.72" (min spend £0.72, '
        "collect the coupon on the page first) "
        'minus £6.38 in coins ("Extra 5% off with coins", needs enough coins)'
    )
    assert "| Your price (logged in) | After coins/coupons | Was |" in md
    (facts,) = [b for b in ae.item_blocks(data, True, [], {}) if isinstance(b, ProductFacts)]
    assert facts.attributes == {"Price after coins and coupons": line.split(":** ", 1)[1]}


def test_offer_that_needs_more_pieces_is_named_but_not_applied() -> None:
    md = ae.item_markdown(item(CABLE), "u", session=ae.LOGGED_IN)
    line = next(x for x in md.splitlines() if "after coins and coupons" in x)
    assert "minus £2.57 in coins" in line
    assert line.endswith(
        'Not applied: multi-buy discount "Buy 3 pieces get 4% off" (needs 3 pieces)'
    )


def test_no_discounts_on_the_page_says_so() -> None:
    data = ae.item_data(ae.pdp_result(recorded(A)["pdp"]) or {}, A)
    md = ae.item_markdown(data, "u", session=ae.LOGGED_IN)
    assert "- **Coins and coupons:** none shown on the page for this item." in md
    assert "After coins/coupons" not in md


def test_logged_out_sheet_carries_no_discount_line() -> None:
    md = ae.item_markdown(item(A), "u", session=ae.NO_SESSION)
    assert "coins" not in md.lower().split("## description")[0]
    (facts,) = [b for b in ae.item_blocks(item(A), False, [], {}) if isinstance(b, ProductFacts)]
    assert facts.attributes is None


@pytest.mark.parametrize(
    ("text", "price", "after", "skipped"),
    [
        ("£2.00 off over £20.00", 25.0, 23.0, []),
        ("£2.00 off over £20.00", 10.0, 10.0, ["minimum spend not reached by one piece"]),
        ("5% off over £10.00", 20.0, 19.0, []),
        ("Special offer", 20.0, 20.0, ["terms not readable"]),
    ],
)
def test_coupon_terms(text, price, after, skipped) -> None:
    found = {"offers": [ae.offer(text, "shopCoupon_atm")], "coins": None}
    result = ae.after_discounts(price, found)
    assert result and result["price"] == after
    assert [why for _, why in result["skipped"]] == skipped


def test_one_offer_per_kind_and_kinds_add_up() -> None:
    found = {
        "offers": [
            ae.offer("£1.00 off over £5.00", "shopCoupon_atm"),
            ae.offer("£3.00 off over £10.00", "shopCoupon_atm"),
            ae.offer("£2.00 off over £10.00", "platformCoupon_atm"),
        ],
        "coins": None,
    }
    result = ae.after_discounts(20.0, found)
    assert result and result["price"] == 15.0
    assert [o["text"] for o, _ in result["applied"]] == [
        "£3.00 off over £10.00",
        "£2.00 off over £10.00",
    ]
    assert [why for _, why in result["skipped"]] == ["another store coupon saves more"]
    assert ae.after_discounts(20.0, {"offers": [], "coins": None}) is None


def test_route_end_to_end_with_live_modules() -> None:
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    body = ("mtopjsonp1(" + json.dumps(with_live(A)) + ")").encode()
    res = run(Browser(page(pdp_capture(A, body=body))), store=store)
    assert res.status == "ok" and "£121.29 for one piece" in res.markdown
    assert 121.29 not in all_prices(res.blocks)  # the block price stays the page price


def test_search_cards_show_coins_for_the_signed_in_price() -> None:
    cards = LIVE["search_cards"]
    first, second, guest = (
        search._row(cards[0], logged_in=True),
        search._row(cards[1], logged_in=True),
        search._row(cards[0]),
    )
    assert first and second and guest
    assert first[9] == "£3.62 after Extra 2% off with coins (needs enough coins)"
    assert second[9] == "none shown"
    assert len(guest) == 9
    store = Store({"aliexpress": Session("aliexpress", "logged_in", COOKIES)})
    result = run_search(EngineReply("ok", 200, URL, html=page_with(cards)), store, COOKIES)
    table = result.blocks[1]
    assert isinstance(table, Table) and table.columns[-1] == search.AFTER
    assert table.rows[0][-1].startswith("£3.62 after")


def test_search_card_coupon_text_is_read() -> None:
    points = [
        {
            "source": "shopCoupon_atm",
            "materials": [{"type": "TEXT", "value": "£1.00 off over £3.00"}],
        },
        {
            "source": "platformFreeShipping_atm",
            "materials": [{"type": "TEXT", "value": "Free shipping over £8.00"}],
        },
    ]
    found = search.card_discounts(points)
    assert [o["text"] for o in found["offers"]] == ["£1.00 off over £3.00"]
    assert search._after((3.69, "GBP"), found) == (
        "£2.69 after £1.00 off over £3.00 (collect the coupon on the page first)"
    )


def test_search_card_with_only_a_bulk_deal_names_it_as_not_applied() -> None:
    points = [{"source": "", "materials": [{"type": "TEXT", "value": "Buy 3 pieces get 4% off"}]}]
    found = search.card_discounts(points)
    assert search._after((3.69, "GBP"), found) == (
        "£3.69, nothing applies to one piece; not applied: Buy 3 pieces get 4% off (needs 3 pieces)"
    )


def test_offers_without_a_base_price_say_there_is_nothing_to_apply_them_to() -> None:
    item = {
        "price": {},
        "variants": [],
        "discounts": {"offers": [ae.offer("£1.00 off over £3.00")]},
    }
    assert ae.discount_line(item, "GBP") == (
        "- **Coins and coupons:** the page shows offers, but no price to apply them to."
    )


def test_zero_amount_coupon_does_not_fall_through_to_percent() -> None:
    zero = {"text": "£0.00 off", "kind": "store coupon", "amount": 0.0}
    after = ae.after_discounts(5.0, {"offers": [zero]})
    assert after and after["price"] == 5.0 and after["applied"] == [(zero, 0.0)]
