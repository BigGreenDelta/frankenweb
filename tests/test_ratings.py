"""Review scores and customer ratings in a page's metadata, from made-up pages."""

import json
from collections.abc import Mapping
from typing import Any

import pytest
from starlette.testclient import TestClient
from test_shop_prices import SHOP, TEXT, blocks, fetch, ld, page, product, shop_router

from frankenweb import core
from frankenweb.envelope import render

MAGAZINE = "https://magazine.example/reviews/lamp-2"
ARTICLE = '<meta property="og:type" content="article">'
SCORE = {"@type": "Rating", "ratingValue": "4.5", "worstRating": "0", "bestRating": "5"}


def review(
    score: object = SCORE, name: str = "Lamp 2", *, by: str = "Made-up Magazine", **more: object
) -> dict[str, Any]:
    publisher = {"publisher": {"@type": "Organization", "name": by}} if by else {}
    author = {"@type": "Person", "name": "A. Writer"}
    written = {"@type": "Review", "author": author, "reviewRating": score, **publisher}
    return {"@type": "Product", "name": name, "review": written, **more}


def magazine(*data: object, heading: str = "Lamp 2 review: bright", extra: str = "") -> dict:
    html = page(*map(ld, data), f"<article>{TEXT}</article>", extra, heading=heading)
    envelope, _ = fetch(html.replace("<head>", f"<head>{ARTICLE}"), MAGAZINE)
    assert envelope["status"] == "ok"
    return envelope


def scores(envelope: dict) -> tuple[object, object, object] | None:
    facts = blocks(envelope, "product_facts")
    if not facts:
        assert "Review score" not in envelope["markdown"]
        return None
    assert facts[0]["rating"] is None
    return facts[0]["review_rating"], facts[0].get("review_rating_scale"), facts[0]["reviewer"]


def test_a_magazine_score_is_under_the_title_and_in_the_facts() -> None:
    line = "**Review score:** 4.5 out of 5, by Made-up Magazine\n\n"
    envelope = magazine(review())
    assert scores(envelope) == (4.5, 5, "Made-up Magazine")
    assert envelope["markdown"].startswith(f"{line}A made-up lamp")
    html = page(ld(review(url=MAGAZINE)), TEXT).replace("<head>", f"<head>{ARTICLE}")
    titled, _ = fetch(html, MAGAZINE)
    assert titled["markdown"].startswith(f"# Made-up lamp\n\n{line}A made-up lamp")
    assert render.to_json(render.from_json(envelope, complete=True)) == envelope


def test_an_asked_for_rating_is_found_in_a_review() -> None:
    html = page(ld(review()), f"<article>{TEXT}</article>", heading="Lamp 2 review")
    router, _ = shop_router(html.replace("<head>", f"<head>{ARTICLE}"), MAGAZINE)
    asked = {"url": MAGAZINE, "format": "json", "intent": {"required": ["rating"]}}
    with TestClient(core.make_app(router, admin=True)) as client:
        envelope = json.loads(client.post("/v0/fetch", json=asked).json()["blocks"][0])
    assert envelope["status"] == "ok"
    assert envelope["extraction"]["fields"]["rating"]["value"] == "4.5"


@pytest.mark.parametrize(
    "data",
    [
        # The name differs from the heading, but the address is the page's own.
        review(name="Lamp_2_as_somebody", url=MAGAZINE),
        {"@graph": [{"@type": "NewsArticle", "headline": "x"}, review(name="Lamp 2 Review")]},
        {**review()["review"], "itemReviewed": {"@type": "Product", "name": "Lamp 2"}},
    ],
)
def test_the_score_of_the_reviewed_product_is_read(data: object) -> None:
    assert scores(magazine(data)) == (4.5, 5, "Made-up Magazine")


@pytest.mark.parametrize(
    "data",
    [
        [review(name="Lamp 2 Pro")],
        [review(name="Lamp 20")],
        [review(url="https://magazine.example/reviews/another-lamp")],
        [{"@type": "ItemList", "itemListElement": [{"@type": "ListItem", "item": review()}]}],
        # A list of the best lamps, with one address and even the same score for all.
        [review(name=f"Lamp {n}", url=f"{MAGAZINE}#{n}") for n in (1, 2)],
        [review(name=f"Lamp {n}", url=MAGAZINE) for n in (1, 2)],
        # Two scores for one product.
        [review(), review({**SCORE, "ratingValue": 2})],
    ],
)
def test_another_products_score_is_not_the_pages(data: list[object]) -> None:
    assert scores(magazine(*data)) is None


@pytest.mark.parametrize(
    ("value", "best"),
    [(0, 5), (6, 5), ("great", 5), ("", 5), (None, 5), (-1, 5), (True, 5), ("90%", 100)],
)
def test_a_broken_value_is_dropped(value: object, best: object) -> None:
    broken = {"@type": "Rating", "ratingValue": value, "bestRating": best}
    assert scores(magazine(review(broken))) is None
    average = {"@type": "AggregateRating", "ratingValue": value, "bestRating": best}
    envelope, _ = fetch(page(ld({**product(), "aggregateRating": average}), TEXT), SHOP)
    assert not blocks(envelope, "product_facts") and "Rating" not in envelope["markdown"]


def stars(*filled: bool, label: str = "Our rating") -> str:
    drawn = "".join(f'<svg><path class="{"full" if f else "line"}"></path></svg>' for f in filled)
    return f"<div><span>{label}</span><div>{drawn}</div></div>"


@pytest.mark.parametrize(
    ("drawn", "scale"),
    [
        (stars(True, True, True, True, False), 5),
        (stars(True, True, True, False, False), None),  # not this score
        (stars(True, True, True, True), None),  # the filled stars alone
        (stars(True, True, True, True, False, label="Lamp 3"), None),
        ("", None),
    ],
)
def test_a_scale_the_metadata_leaves_out_comes_from_the_drawn_stars(
    drawn: str, scale: int | None
) -> None:
    envelope = magazine(review({"@type": "Rating", "ratingValue": 4}), extra=drawn)
    assert scores(envelope) == (4, scale, "Made-up Magazine")
    shown = "4 out of 5" if scale else "4 (the page does not state the scale)"
    assert f"**Review score:** {shown}, by" in envelope["markdown"]


def shop(average: Mapping[str, object], *parts: str, **more: object) -> dict:
    data = {**product(price="25"), "aggregateRating": {"@type": "AggregateRating", **average}}
    envelope, _ = fetch(page(ld({**data, **more}), TEXT, *parts), SHOP)
    return envelope


def test_a_shop_gives_its_customers_average_with_scale_and_count() -> None:
    envelope = shop({"ratingValue": "4.6", "reviewCount": "1,138", "bestRating": "5"})
    (facts,) = blocks(envelope, "product_facts")
    assert (facts["rating"], facts["rating_scale"], facts["rating_count"]) == (4.6, 5, 1138)
    assert "review_rating" not in facts and facts["price"]["amount"] == 25
    line = "**Rating:** 4.6 out of 5, the average of 1138 customer ratings"
    assert envelope["markdown"].startswith(f"# Made-up lamp\n\n{line}\n\n")
    assert envelope["extraction"]["fields"]["rating"]["value"] == "4.6"


@pytest.mark.parametrize(
    ("label", "scale"),
    [
        ('<a title="4.4 out of 5 stars" href="#r">(34)</a>', 5),
        ("<p>4.40/5</p>", 5),
        ("<p>4.1 out of 5</p>", None),
        ("<p>4.4 out of 5</p><p>4.4 out of 10</p>", None),
        ("", None),
    ],
)
def test_a_missing_scale_is_not_guessed(label: str, scale: int | None) -> None:
    envelope = shop({"ratingValue": 4.4, "reviewCount": 34}, label)
    (facts,) = blocks(envelope, "product_facts")
    assert (facts["rating"], facts.get("rating_scale"), facts["rating_count"]) == (4.4, scale, 34)


def test_an_average_of_no_ratings_is_dropped() -> None:
    (facts,) = blocks(shop({"ratingValue": 5, "bestRating": 5, "reviewCount": 0}), "product_facts")
    assert facts["rating"] is None and "rating_scale" not in facts


def test_a_customers_review_is_not_the_shops_score() -> None:
    average = {"ratingValue": 4.5, "bestRating": 5, "ratingCount": 2}
    for by in ("", "A Review Service"):
        written = review(by=by)["review"]
        for more in (written, [written], [written, written]):
            (facts,) = blocks(shop(average, review=more), "product_facts")
            assert facts["rating"] == 4.5 and "review_rating" not in facts
    # A shop system can call its product pages articles.
    envelope = magazine({**review(by=""), **product("Lamp 2", price=5)})
    assert "Review score" not in envelope["markdown"]


def test_a_rating_stays_when_the_price_is_uncertain() -> None:
    offer = {"@type": "Offer", "price": "25", "priceCurrency": "GBP", "sku": "C"}
    average = {"ratingValue": 4, "bestRating": 5}
    envelope = shop(average, sku="P", offers=offer)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"] is None and facts["rating"] == 4
    assert "the average of customer ratings" in envelope["markdown"]


def test_half_an_emoji_in_the_reviewers_name_does_not_lose_the_page() -> None:
    assert scores(magazine(review(by="Mag \ud83d"))) == (4.5, 5, "Mag ?")
