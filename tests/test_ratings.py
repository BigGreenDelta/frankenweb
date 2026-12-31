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
    written = {"@type": "Review", "reviewRating": score, **publisher}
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
    line = "**Review score:** Lamp 2, 4.5 out of 5, by Made-up Magazine\n\n"
    envelope = magazine(review())
    assert scores(envelope) == (4.5, 5, "Made-up Magazine")
    assert envelope["markdown"].startswith(f"# Lamp 2 review: bright\n\n{line}A made-up lamp")
    html = page(ld(review(name="Made-up lamp", url=MAGAZINE)), TEXT).replace(
        "<head>", f"<head>{ARTICLE}"
    )
    titled, _ = fetch(html, MAGAZINE)
    line = line.replace("Lamp 2", "Made-up lamp")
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
        review(url=MAGAZINE),
        {"@graph": [{"@type": "NewsArticle", "headline": "x"}, review(name="Lamp 2 Review")]},
        {**review()["review"], "itemReviewed": {"@type": "Product", "name": "Lamp 2"}},
    ],
)
def test_the_score_of_the_reviewed_product_is_read(data: object) -> None:
    assert scores(magazine(data)) == (4.5, 5, "Made-up Magazine")


def test_a_best_list_gives_each_product_its_own_scores_in_order() -> None:
    first = review(name="Desk lamp", url=MAGAZINE + "#desk")
    second = review({"ratingValue": 8, "bestRating": 10}, name="Floor lamp", by="Lamp Monthly")
    second["aggregateRating"] = {"ratingValue": 4, "ratingCount": 36}
    items = [{"@type": "ListItem", "item": item} for item in (first, second)]
    data = {"mainEntity": {"@type": "ItemList", "itemListElement": items}}
    envelope = magazine(data, heading="The best lamps")
    assert envelope["markdown"].startswith(
        "# The best lamps\n\n"
        "**Review score:** Desk lamp, 4.5 out of 5, by Made-up Magazine\n\n"
        "**Review score:** Floor lamp, 8 out of 10, by Lamp Monthly\n\n"
        "**Rating:** Floor lamp, 4 out of 5, the average of 36 customer ratings\n\n"
    )
    assert not blocks(envelope, "product_facts")
    assert not envelope["extraction"]["fields"].get("rating", {}).get("value")


def test_an_unrated_product_still_counts_as_a_product() -> None:
    envelope = magazine(review(), product("Lamp 3"), heading="Lamp 2 vs Lamp 3")
    assert "Lamp 2, 4.5 out of 5" in envelope["markdown"]
    assert not blocks(envelope, "product_facts")


def test_a_shop_rating_belongs_to_the_shop() -> None:
    shop = {"@type": "Organization", "name": "Lamp shop", "aggregateRating": SCORE}
    envelope = magazine(product(), shop)
    assert "Lamp shop, 4.5 out of 5" in envelope["markdown"]
    assert not blocks(envelope, "product_facts")


def test_an_explicit_item_reviewed_names_the_product() -> None:
    lamp = review()
    lamp["review"]["itemReviewed"] = product("Lamp 3")
    envelope = magazine(lamp)
    assert "Lamp 3, 4.5 out of 5" in envelope["markdown"]
    assert "Lamp 2, 4.5" not in envelope["markdown"]
    assert not blocks(envelope, "product_facts")


def test_multiple_reviews_are_all_shown_without_selecting_one() -> None:
    lamp = review()
    lamp["review"] = [lamp["review"], review({"ratingValue": 2}, by="Lamp Weekly")["review"]]
    envelope = magazine(lamp)
    assert "Lamp 2, 4.5 out of 5, by Made-up Magazine" in envelope["markdown"]
    assert "Lamp 2, 2 out of 5, by Lamp Weekly" in envelope["markdown"]
    assert not blocks(envelope, "product_facts")


def test_a_list_with_scores_in_the_product_title_blocks() -> None:
    cards = "".join(
        f'<div class="featured_product_title_wrapper"><div class="featured__title">{name}</div>'
        f'<span itemprop="reviewRating"><meta itemprop="ratingValue" content="{score}">'
        '<meta itemprop="bestRating" content="100.0"></span></div>'
        for name, score in (("Desk lamp", 100), ("Floor lamp", 90))
    )
    html = page(cards, TEXT, heading="Best lamps").replace(
        "<head>", '<head><meta property="og:site_name" content="Lamp Weekly">'
    )
    envelope, _ = fetch(html, MAGAZINE)
    assert "Desk lamp, 100 out of 100, by Lamp Weekly" in envelope["markdown"]
    assert "Floor lamp, 90 out of 100, by Lamp Weekly" in envelope["markdown"]
    assert not blocks(envelope, "product_facts")


def test_a_nested_products_microdata_is_read_once_under_its_own_name() -> None:
    data = """
    <div itemscope itemtype="https://schema.org/Product">
      <span itemprop="name">Desk lamp</span>
      <div itemscope itemtype="https://schema.org/Product">
        <meta itemprop="name" content="Light bulb">
        <div itemprop="aggregateRating" itemscope>
          <span itemprop="ratingValue">4.8</span><meta itemprop="ratingCount" content="7">
        </div>
      </div>
    </div>"""
    envelope = magazine(extra=data)
    assert envelope["markdown"].count("**Rating:**") == 1
    assert "Light bulb, 4.8 out of 5, the average of 7 customer ratings" in envelope["markdown"]
    assert not blocks(envelope, "product_facts")


def test_broken_records_do_not_lose_other_scores_or_the_page() -> None:
    bad = '<script type="application/ld+json">{</script>'
    data = [None, [], {"@type": [{}]}, {"ratingValue": {}}, SCORE]
    envelope = magazine(review(data, by=""), extra=bad)
    assert "**Review score:** Lamp 2, 4.5 out of 5\n" in envelope["markdown"]
    (facts,) = blocks(envelope, "product_facts")
    assert facts["review_rating"] == 4.5 and "reviewer" not in facts


def test_zero_on_a_scale_that_includes_zero_is_a_score() -> None:
    assert scores(magazine(review({**SCORE, "ratingValue": 0}))) == (0, 5, "Made-up Magazine")


@pytest.mark.parametrize(
    ("value", "best"),
    [(6, 5), ("great", 5), ("", 5), (None, 5), (-1, 5), (True, 5), ("90%", 100)],
)
def test_a_broken_value_is_dropped(value: object, best: object) -> None:
    broken = {"@type": "Rating", "ratingValue": value, "bestRating": best}
    assert scores(magazine(review(broken))) is None
    average = {"@type": "AggregateRating", "ratingValue": value, "bestRating": best}
    envelope, _ = fetch(page(ld({**product(), "aggregateRating": average}), TEXT), SHOP)
    assert not blocks(envelope, "product_facts") and "Rating" not in envelope["markdown"]


def test_headings_urls_and_lists_do_not_filter_scores() -> None:
    lamp = review(name="Desk lamp", url="https://magazine.example/other")
    envelope = magazine(lamp, {"@type": "ItemList"}, heading="Best lamps vs torches")
    assert scores(envelope) == (4.5, 5, "Made-up Magazine")
    assert "Desk lamp, 4.5 out of 5" in envelope["markdown"]


def test_a_counted_average_is_shown_as_an_average() -> None:
    average = {"@type": "AggregateRating", "ratingValue": 4, "ratingCount": 80}
    envelope = magazine(review(average))
    assert "Lamp 2, 4 out of 5, the average of 80 customer ratings" in envelope["markdown"]
    (facts,) = blocks(envelope, "product_facts")
    assert facts["rating"] == 4 and "review_rating" not in facts


def test_drawn_stars_cannot_rescue_a_score_above_the_default_scale() -> None:
    stars = "<div><span>Our rating</span>" + "<svg></svg>" * 5 + "</div>"
    assert scores(magazine(review({"@type": "Rating", "ratingValue": 5.6}), extra=stars)) is None


def shop(average: Mapping[str, object], *parts: str, **more: object) -> dict:
    data = {**product(price="25"), "aggregateRating": {"@type": "AggregateRating", **average}}
    envelope, _ = fetch(page(ld({**data, **more}), TEXT, *parts), SHOP)
    return envelope


def test_a_shop_gives_its_customers_average_with_scale_and_count() -> None:
    envelope = shop({"ratingValue": "4.6", "reviewCount": "1,138", "bestRating": "5"})
    (facts,) = blocks(envelope, "product_facts")
    assert (facts["rating"], facts["rating_scale"], facts["rating_count"]) == (4.6, 5, 1138)
    assert "review_rating" not in facts and facts["price"]["amount"] == 25
    line = "**Rating:** Made-up lamp, 4.6 out of 5, the average of 1138 customer ratings"
    assert envelope["markdown"].startswith(f"# Made-up lamp\n\n{line}\n\n")
    assert envelope["extraction"]["fields"]["rating"]["value"] == "4.6"


def test_an_average_without_rounding_is_read() -> None:
    (facts,) = blocks(shop({"ratingValue": 4.833333333333333, "ratingCount": 12}), "product_facts")
    assert facts["rating"] == 4.833333333333333


def test_unrelated_text_cannot_change_the_default_scale() -> None:
    envelope = shop({"ratingValue": 4, "reviewCount": 34}, "<p>Available on 4/12</p>")
    (facts,) = blocks(envelope, "product_facts")
    assert (facts["rating"], facts["rating_scale"], facts["rating_count"]) == (4, 5, 34)


def test_an_average_of_no_ratings_is_shown_as_stated() -> None:
    envelope = shop({"ratingValue": 5, "bestRating": 5, "reviewCount": 0})
    (facts,) = blocks(envelope, "product_facts")
    assert (facts["rating"], facts["rating_count"]) == (5, 0)
    assert "the average of 0 customer ratings" in envelope["markdown"]


@pytest.mark.parametrize("best", [None, "", 0])
def test_an_empty_scale_is_the_default_scale(best: object) -> None:
    (facts,) = blocks(shop({"ratingValue": 4.4, "bestRating": best}), "product_facts")
    assert (facts["rating"], facts["rating_scale"]) == (4.4, 5)


def test_a_product_named_twice_is_one_product() -> None:
    average = {"ratingValue": 4.4, "ratingCount": 10}
    same = {"@type": "Product", "name": "Made-up lamp"}
    again = (
        '<div itemscope itemtype="https://schema.org/Product">'
        '<span itemprop="name">Made-up lamp</span><div itemprop="aggregateRating" itemscope>'
        '<span itemprop="ratingValue">4.4</span><meta itemprop="ratingCount" content="10">'
        "</div></div>"
    )
    envelope = shop(average, again, review={**review()["review"], "itemReviewed": same})
    (facts,) = blocks(envelope, "product_facts")
    assert facts["rating"] == 4.4
    assert envelope["markdown"].count("customer ratings") == 1


def test_a_score_names_its_item_by_reference_or_says_it_has_no_name() -> None:
    lamps = [{"@type": "Product", "name": f"Lamp {n}", "@id": f"#{n}"} for n in (2, 3)]
    rated = [
        {"@type": "Review", "itemReviewed": {"@id": f"#{n}"}, "reviewRating": {"ratingValue": n}}
        for n in (2, 3, 4)
    ]
    text = magazine({"@graph": [*lamps, *rated]})["markdown"]
    assert "**Review score:** Lamp 2, 2 out of 5" in text
    assert "**Review score:** Lamp 3, 3 out of 5" in text
    assert "**Review score:** unnamed item, 4 out of 5" in text


def test_a_shop_shows_both_the_average_and_the_individual_review() -> None:
    average = {"ratingValue": 4, "ratingCount": 80}
    envelope = shop(average, review=review()["review"])
    (facts,) = blocks(envelope, "product_facts")
    assert facts["rating"] == 4 and facts["review_rating"] == 4.5
    assert "Made-up lamp, 4 out of 5, the average of 80 customer ratings" in envelope["markdown"]
    assert "Made-up lamp, 4.5 out of 5, by Made-up Magazine" in envelope["markdown"]
    assert envelope["extraction"]["fields"]["rating"]["value"] == "4.0"


def test_a_rating_stays_when_the_price_is_uncertain() -> None:
    offer = {"@type": "Offer", "price": "25", "priceCurrency": "GBP", "sku": "C"}
    average = {"ratingValue": 4, "bestRating": 5}
    envelope = shop(average, sku="P", offers=offer)
    (facts,) = blocks(envelope, "product_facts")
    assert facts["price"] is None and facts["rating"] == 4
    assert "the average of customer ratings" in envelope["markdown"]


def test_half_an_emoji_in_the_reviewers_name_does_not_lose_the_page() -> None:
    assert scores(magazine(review(by="Mag \ud83d"))) == (4.5, 5, "Mag ?")
