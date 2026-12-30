"""Product facts (title, rating, price, availability) read from page markup.

Text extraction keeps prose and drops or mixes up the small widgets a shopper cares
about: Amazon's star rating sits in an attribute, and the "similar products"
carousels around it carry their own stars, so the extracted text can show another
product's rating or none. This reads those fields from the HTML itself and gives a
short Markdown section for above the page text plus a typed product_facts block.

Sources, in order: Amazon's product page widgets, then schema.org Product JSON-LD
(used by most other shops). The Amazon apex price selectors and delivery
split include the maintainer's changes from fork commit edd6409.
"""

import json
import os
import re
from collections.abc import Iterable
from dataclasses import replace
from typing import Any
from urllib.parse import urlparse

from lxml import etree

from .. import ratings
from ..envelope.tokens import utf8
from ..envelope.types import OfferType, Price, ProductFacts, Table, price_label
from ..envelope.urls import resolve

_AMAZON_HOST = re.compile(r"(^|\.)amazon\.[a-z.]+$")
_AMAZON_PRODUCT_PATH = re.compile(r"/(dp|gp/product|gp/aw/d)/[A-Z0-9]{10}")
_SPACES = re.compile(r"\s+")
HEAD = "## Product facts (from page markup)\n\n"


def _clean(text: str | None) -> str:
    return _SPACES.sub(" ", utf8(text or "")).strip()


def drop_code(tree: Any) -> Any:
    """tree without script, style and template elements: nobody is shown their text,
    so it must never become a product fact."""
    etree.strip_elements(tree, "script", "style", "template", with_tail=False)
    return tree


def _first_text(tree: Any, xpaths: Iterable[str]) -> str:
    for xp in xpaths:
        for node in tree.xpath(xp):
            text = _clean(node if isinstance(node, str) else node.text_content())
            if text:
                return text
    return ""


# The text of a help link that can stand where a seller's name goes.
_HELP_LINK = re.compile(r"(?:learn|find out) more\b", re.I)


def _seller_name(tree: Any, xpaths: Iterable[str]) -> str:
    """The first text at xpaths that is a seller's name, or "" when there is none."""
    for xp in xpaths:
        for node in tree.xpath(xp):
            text = _clean(node.text_content())
            if text and not _HELP_LINK.match(text):
                return text
    return ""


def _amazon_offers(tree: Any, facts: dict[str, str]) -> None:
    renewed = bool(re.search(r"\(Renewed(?: Premium)?\)$", facts.get("Title", ""), re.IGNORECASE))
    used_price = _first_text(tree, ['//*[@id="usedBuySection"]//*[contains(@class,"offer-price")]'])
    featured_used = bool(
        tree.xpath(
            '//*[@id="usedOnlyBuybox" or (@id="sellerProfileTriggerId" and @data-is-ubb="true")]'
        )
    )
    featured_seller = facts.get("Seller", "") if featured_used else ""
    new_price = _first_text(
        tree,
        [
            '//*[@id="newBuyBoxPrice"]',
            '//*[@id="buyNewSection"]//*[contains(@class,"offer-price")]',
            '//*[@data-buying-option-type="NEW"]//*[contains(@class,"apex-pricetopay-value")]/span',
        ],
    )
    if renewed:
        facts["Offer type"] = "used"
        facts["Condition"] = "Renewed"
    elif new_price:
        facts["Price"] = new_price
        facts["Offer type"] = "new"
        if featured_used:
            facts.pop("Seller", None)
            facts.pop("Delivery", None)
            facts.pop("Availability", None)
    if not used_price and not featured_used:
        return

    seller = (
        _seller_name(
            tree,
            [
                '//*[@id="usedbuyBox"]//*[@id="sellerProfileTriggerId"]',
                '//*[@id="usedbuyBox"]//a[@data-is-ubb="true"]',
            ],
        )
        or featured_seller
    )
    condition = _first_text(
        tree, ['//*[@id="usedbuyBox"]//strong[starts-with(normalize-space(.),"Used:")]']
    )
    note = _first_text(
        tree, ['//*[@id="usedbuyBox"]//strong[normalize-space(.)="Comment:"]/parent::*']
    )
    prefix = "Other " if not featured_used or (new_price and not renewed) else ""
    if used_price:
        facts[prefix + "Price"] = used_price
    if seller:
        facts[prefix + "Seller"] = seller
    facts[prefix + "Offer type"] = (
        "amazon_resale" if seller.casefold() == "amazon resale" else "used"
    )
    grade = condition.removeprefix("Used:").strip()
    if grade:
        facts[prefix + "Condition"] = f"Renewed, {grade}" if renewed and not prefix else grade
    if note:
        facts[prefix + "Condition note"] = note.removeprefix("Comment:").strip()


def _amazon_no_price(tree: Any, facts: dict[str, str]) -> None:
    """Say there is no price on a page that shows no offer of its own."""
    if "Price" in facts or "Other Price" in facts:
        return
    other_sellers = _first_text(tree, ['//*[@id="buybox-see-all-buying-choices"]'])
    if other_sellers and "Availability" not in facts:
        facts["Availability"] = (
            f'No featured offer. The page shows "{other_sellers}": '
            "other sellers' offers, not loaded."
        )
    if other_sellers or "unavailable" in facts.get("Availability", "").lower():
        facts["Price"] = "no price shown"


_AMAZON_DELIVERY = '//*[@id="mir-layout-DELIVERY_BLOCK" or @id="deliveryBlockMessage"]'
_ORDER_CUTOFF = re.compile(r"\bOrder within\s+(?:\d+\s*(?:hours?|hrs?|minutes?|mins?)\b\s*)+", re.I)


def amazon_prime(node: Any) -> bool:
    return bool(
        node.xpath(
            "descendant-or-self::*["
            'contains(concat(" ",normalize-space(@class)," ")," a-icon-prime ")'
            ' or @aria-label="Amazon Prime" or @aria-label="Prime"'
            ' or translate(@data-csa-c-delivery-benefit,"PRIME","prime")="prime"]'
        )
    )


def delivery_text(text: str) -> str:
    """One line, with no space before a full stop or comma (markup leaves one)."""
    return re.sub(r" ([.,])(?!\d)", r"\1", _clean(text))


def amazon_delivery(text: str) -> str:
    """Keep the delivery estimate and any cut-off after the Details link."""
    text = delivery_text(text)
    estimate = re.split(r"\s+Details\b", text, maxsplit=1, flags=re.I)[0]
    cutoff = _ORDER_CUTOFF.search(text)
    if cutoff and cutoff.start() >= len(estimate):
        estimate += " " + cutoff[0].strip()
    return estimate.strip()


def _amazon(tree: Any, *, signed_in: bool = False) -> dict[str, str]:
    facts: dict[str, str] = {}
    title = _first_text(tree, ['//*[@id="productTitle"]'])
    if title:
        facts["Title"] = title
    stars = _first_text(
        tree,
        [
            '//*[@id="acrPopover"]/@title',
            '//*[@id="averageCustomerReviews"]//*[contains(@class,"a-icon-alt")]',
        ],
    )
    count = _first_text(tree, ['//*[@id="acrCustomerReviewText"]'])
    if stars:
        rating = stars
        if count:
            n = count.strip("()")
            rating += f" ({n}{'' if 'rating' in n.lower() else ' ratings'})"
        facts["Rating"] = rating
    elif tree.xpath('//*[@id="averageCustomerReviews_feature_div"]'):
        # The widget is there but empty: a new listing nobody has rated yet.
        # (Stars elsewhere on such pages belong to carousels or hidden templates.)
        facts["Rating"] = "no customer ratings yet"
    price = _first_text(
        tree,
        [
            '//*[@id="corePriceDisplay_desktop_feature_div"]//*[contains(@class,"apex-pricetopay-value")]//*[contains(@class,"a-offscreen")]',
            # Newer pages leave a-offscreen blank and show the price beside it;
            # the generic a-price fallback below would then pick a unit price.
            '//*[@id="corePriceDisplay_desktop_feature_div"]//*[contains(@class,"apex-pricetopay-value")]/span[@aria-hidden="true"]',
            '//*[@id="corePriceDisplay_desktop_feature_div"]//*[contains(@class,"a-price")]//*[contains(@class,"a-offscreen")]',
            '//*[@id="corePrice_feature_div"]//*[contains(@class,"a-offscreen")]',
            '//*[contains(@class,"apex-pricetopay-value")]//*[contains(@class,"a-offscreen")]',
            '//*[@id="priceblock_ourprice"]',
            '//*[@id="priceblock_dealprice"]',
        ],
    )
    if price:
        facts["Price"] = price
    availability = _first_text(tree, ['//*[@id="availability"]/span', '//*[@id="availability"]'])
    if availability:
        facts["Availability"] = availability[:120]
    delivery = _first_text(
        tree, ['//*[@id="mir-layout-DELIVERY_BLOCK"]', '//*[@id="deliveryBlockMessage"]']
    )
    if delivery:
        # The first line only: "FREE delivery <dates> ...", without the links.
        facts["Delivery"] = re.split(r" Details\b", delivery_text(delivery), maxsplit=1)[0][:160]
    if signed_in:
        panels = tree.xpath(_AMAZON_DELIVERY)
        if panels:
            panel = panels[0]
            text = " ".join(panel.itertext())
            if estimate := amazon_delivery(text):
                facts["Delivery"] = estimate
    seller = _seller_name(
        tree,
        [
            '//*[@id="sellerProfileTriggerId" and '
            'not(ancestor::*[@id="usedbuyBox" or @id="usedBuySection"])]',
            '//*[@id="merchantInfoFeature_feature_div"]//*[contains(@class,"offer-display-feature-text-message")]',
        ],
    )
    if seller:
        facts["Seller"] = seller[:120]
    _amazon_offers(tree, facts)
    _amazon_no_price(tree, facts)
    bought = _first_text(tree, ['//*[@id="social-proofing-faceout-title-tk_bought"]'])
    if bought:
        facts["Recent sales"] = bought
    return facts


def _walk_ld(data: Any) -> Iterable[dict]:
    if isinstance(data, list):
        for item in data:
            yield from _walk_ld(item)
    elif isinstance(data, dict):
        kind = data.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if "Product" in kinds or "ProductGroup" in kinds:
            yield data
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in data:
                yield from _walk_ld(data[key])


def _ld_blobs(text: str) -> Iterable[Any]:
    """Every JSON value in a script tag; some shops put several in one tag."""
    decoder = json.JSONDecoder()
    text = text.strip()
    pos = 0
    while pos < len(text):
        try:
            value, end = decoder.raw_decode(text, pos)
        except ValueError, RecursionError:
            return
        yield value
        pos = end
        while pos < len(text) and text[pos] in " \t\r\n,;":
            pos += 1


def _offer(offers: Any) -> tuple[str, str]:
    """(price, availability) from an Offer, AggregateOffer or a list of them."""
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    if not isinstance(offers, dict):
        return "", ""
    price = offers.get("price")
    if price is None:
        low, high = offers.get("lowPrice"), offers.get("highPrice")
        if low is not None:
            price = f"{low}-{high}" if high not in (None, low) else low
    if price is None:
        spec = offers.get("priceSpecification")
        if isinstance(spec, list):
            spec = spec[0] if spec else {}
        if isinstance(spec, dict):
            price = spec.get("price")
            offers = {
                **offers,
                "priceCurrency": offers.get("priceCurrency") or spec.get("priceCurrency"),
            }
    text = f"{price} {offers.get('priceCurrency') or ''}".strip() if price is not None else ""
    avail = offers.get("availability")
    return text, str(avail).rsplit("/", 1)[-1] if avail else ""


def _ld_facts(product: dict) -> dict[str, str]:
    facts: dict[str, str] = {}
    if product.get("name"):
        facts["Title"] = _clean(str(product["name"]))
    rating = product.get("aggregateRating") or {}
    if isinstance(rating, dict) and rating.get("ratingValue") is not None:
        best = rating.get("bestRating") or 5
        text = f"{rating['ratingValue']} out of {best}"
        n = rating.get("reviewCount") or rating.get("ratingCount")
        if n is not None:
            text += f" ({n} ratings)"
        facts["Rating"] = text
    price, avail = _offer(product.get("offers"))
    if price:
        facts["Price"] = price
    if avail:
        facts["Availability"] = avail
    variants = product.get("hasVariant")
    if isinstance(variants, dict):
        variants = [variants]
    if isinstance(variants, list) and variants:
        # A ProductGroup: each variant carries its own price.
        items = [v for v in variants if isinstance(v, dict)]
        names = [_clean(str(v.get("name") or v.get("sku") or "variant")) for v in items]
        # Variant names usually repeat the product name: keep only the part after it.
        shared = os.path.commonprefix(names) if len(names) > 1 else ""
        cut = shared.rfind(" - ") + 3 if " - " in shared else 0
        rows, amounts, currency = [], [], ""
        for v, name in list(zip(items, names, strict=True))[:12]:
            v_price, v_avail = _offer(v.get("offers"))
            rows.append(
                f"{name[cut:] or name}: {v_price or 'no price'}"
                + (f" ({v_avail})" if v_avail else "")
            )
            num = re.match(r"(\d+(?:\.\d+)?)\s*([A-Z]{3})?$", v_price)
            if num:
                amounts.append(float(num.group(1)))
                currency = num.group(2) or currency
        if rows:
            facts["Variants"] = "; ".join(rows) + (" ..." if len(items) > 12 else "")
            if "Price" not in facts and amounts:
                low, high = min(amounts), max(amounts)
                span = f"{low:g}" if low == high else f"{low:g}-{high:g}"
                facts["Price"] = f"{span} {currency}".strip()
    return facts


def _json_ld(tree: Any) -> dict[str, str]:
    for script in tree.xpath('//script[@type="application/ld+json"]'):
        for data in _ld_blobs(script.text_content() or ""):
            for product in _walk_ld(data):
                facts = _ld_facts(product)
                if len(facts) > 1:
                    return facts
    return {}


def parse_html(html: str) -> Any:
    if not html or "<" not in html:
        return None
    try:
        import lxml.html

        return lxml.html.fromstring(html)
    except Exception:  # noqa: BLE001 - no facts from a page lxml cannot read
        return None


def detail_price(html: str) -> ProductFacts | None:
    """Read one product detail panel, excluding listings and related products."""
    tree = parse_html(html)
    if tree is None:
        return None
    panels = drop_code(tree).find_class("product_main")
    if len(panels) != 1 or len(panels[0].xpath("./h1[normalize-space()]")) != 1:
        return None
    prices = panels[0].find_class("price_color")
    if len(prices) != 1:
        return None
    text = _clean(prices[0].text_content())
    if len(text) > 64 or len(_AMOUNT.findall(text)) != 1:
        return None
    price = parse_price(text)
    return ProductFacts(price) if price else None


def facts(html: str, url: str, *, signed_in: bool = False) -> dict[str, str]:
    """The facts found in html, by label (Title, Rating, Price, ...); {} for none."""
    tree = parse_html(html)
    if tree is None:
        return {}
    parsed = urlparse(url)
    found: dict[str, str] = {}
    linked = _json_ld(tree)  # reads script tags, so before they are dropped
    if _AMAZON_HOST.search(parsed.hostname or "") and _AMAZON_PRODUCT_PATH.search(parsed.path):
        found = _amazon(drop_code(tree), signed_in=signed_in)
    if not found.get("Rating") or not found.get("Price"):
        for key, value in linked.items():
            found.setdefault(key, value)
    if not any(k in found for k in ("Rating", "Price")):
        return {}
    return found


def markdown(found: dict[str, str], extra: list[str] | None = None) -> str:
    """The "Product facts" section; extra lines (whose prices) go first."""
    metadata = {
        "Offer type",
        "Condition",
        "Condition note",
        "Other Seller",
        "Other Offer type",
        "Other Condition",
        "Other Condition note",
    }
    lines = list(extra or [])
    for key, value in found.items():
        if key in metadata:
            continue
        if key in ("Price", "Other Price"):
            prefix = "Other " if key == "Other Price" else ""
            value = price_label(
                value,
                found.get(prefix + "Offer type"),
                found.get(prefix + "Condition"),
                found.get(prefix + "Condition note"),
                found.get("Other Seller") if prefix else None,
            )
            if prefix:
                key = "Other offer"
        lines.append(f"- **{key}:** {value}")
    return HEAD + "\n".join(lines) + "\n" if lines else ""


# ---------------------------------------------------------------- typed values

_SYMBOLS = (
    ("US $", "USD"),
    ("US$", "USD"),
    ("£", "GBP"),
    ("€", "EUR"),
    ("$", "USD"),
    ("￡", "GBP"),
)
_AMOUNT = re.compile(r"\d[\d,]*(?:\.\d+)?")
_CODE = re.compile(r"\b(GBP|EUR|USD|CAD|AUD|JPY|CNY|CHF|SEK|NOK|DKK|PLN)\b")


def parse_price(text: str, default_currency: str = "") -> Price | None:
    """A Price from "£17.19", "17.19 GBP" or "US $3.10"; None without an amount or a
    currency. A range ("10-12 GBP") gives its low end."""
    text = (text or "").strip()
    m = _AMOUNT.search(text)
    if not m:
        return None
    code = _CODE.search(text)
    currency = code.group(1) if code else ""
    if not currency:
        currency = next((c for sym, c in _SYMBOLS if sym in text), default_currency)
    if not currency:
        return None
    try:
        return Price(float(m.group(0).replace(",", "")), currency)
    except ValueError:
        return None


_RATING = re.compile(r"(\d(?:\.\d+)?)\s*out of\s*5")


def parse_rating(text: str) -> float | None:
    m = _RATING.search(text or "")
    return float(m.group(1)) if m else None


def block(found: dict[str, str]) -> ProductFacts:
    """The typed product_facts block for these facts."""
    return ProductFacts(
        price=offer_price(found),
        rating=parse_rating(found.get("Rating", "")),
        availability=found.get("Availability", ""),
        seller=found.get("Seller", ""),
        delivery=found.get("Delivery", ""),
        other_price=offer_price(found, "Other "),
    )


def offer_price(found: dict[str, str], prefix: str = "") -> Price | None:
    price = parse_price(found.get(prefix + "Price", ""))
    if price is None:
        return None
    kind = found.get(prefix + "Offer type")
    offer_type: OfferType | None = kind if kind in ("new", "used", "amazon_resale") else None
    return replace(
        price,
        offer_type=offer_type,
        condition=found.get(prefix + "Condition"),
        condition_note=found.get(prefix + "Condition note"),
        seller=found.get("Other Seller") if prefix else None,
    )


# ---------------------------------------------------- products of an ordinary page

_LD_AMOUNT = re.compile(r"\d{1,15}(?:\.\d{1,6})?")
_CURRENCY = re.compile(r"[A-Z]{3}")
_MONEY = re.compile(r"[£€$]\s?(\d[\d,]*(?:\.\d+)?)")


def stock_label(value: object) -> str:
    """ "https://schema.org/OutOfStock" or "OutOfStock" as "Out of stock"."""
    name = _clean(value).rsplit("/", 1)[-1] if isinstance(value, str) else ""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).capitalize()


def _ld_price(offer: dict[str, Any], key: str) -> Price | None:
    """A plain positive amount with its currency. Shops write 0 for "no price"."""
    amount, currency = str(offer.get(key)), str(offer.get("priceCurrency"))
    if not _LD_AMOUNT.fullmatch(amount) or not _CURRENCY.fullmatch(currency):
        return None
    if not float(amount):
        return None
    condition = stock_label(offer.get("itemCondition")).removesuffix(" condition")
    # New is what a shop sells unless it says otherwise.
    return Price(float(amount), currency, condition=None if condition in ("", "New") else condition)


def _single_offer(product: dict[str, Any]) -> dict[str, Any]:
    """The product's only offer, or {}: several offers do not have one price."""
    offers = product.get("offers")
    if isinstance(offers, list) and len(offers) == 1:
        offers = offers[0]
    if not isinstance(offers, dict):
        return {}
    return {"itemCondition": product.get("itemCondition"), **offers}


def ld_product(product: dict[str, Any]) -> ProductFacts | None:
    """Price and stock from the JSON-LD Product a page is about, or None without them."""
    offer = _single_offer(product)
    price, note = _ld_price(offer, "price"), ""
    if price is None and (price := _ld_price(offer, "lowPrice")):
        note = "the lowest price the page states for its offers"
    stock = stock_label(offer.get("availability"))
    if price is None and not stock:
        return None
    return ProductFacts(price, availability=stock, prices=note)


def with_ratings(facts: ProductFacts | None, found: ratings.Ratings) -> ProductFacts | None:
    """facts with the page's scores; a new block when the page gave only scores."""
    review, customers = found.review, found.customers
    if review:
        facts = replace(
            facts or ProductFacts(),
            review_rating=review.value,
            review_rating_scale=review.scale,
            reviewer=review.by or None,
        )
    if customers:
        facts = replace(
            facts or ProductFacts(),
            rating=customers.value,
            rating_scale=customers.scale,
            rating_count=customers.count,
        )
    return facts


def _model_cards(tree: Any, base: str) -> list[list[str]]:
    """The models on a Dyson list page. Its JSON-LD leaves out the sold-out ones and
    the old prices."""
    rows = []
    for card in tree.find_class("js-trade-up-item"):
        name = _first_text(card, ['.//*[contains(@class, "js-trade-up-item-name")]'])
        price = _first_text(card, [".//@data-product-price"])
        if not name or not price:
            continue
        stock = _first_text(card, ['.//*[contains(@class, "trade-up-item__stock-message")]'])
        if not stock and card.find_class("js-add-to-basket-button"):
            stock = "In stock"
        href = _first_text(card, ['.//a[contains(@class, "trade-up-item__button")]/@href'])
        was = _first_text(card, [".//@data-was-price"]).removeprefix("Was ")
        rows.append([name, price, was, stock.rstrip("."), resolve(base, href)])
    return rows


def _ld_list(tree: Any, base: str) -> list[list[str]]:
    """The priced products of the page's only JSON-LD ItemList."""
    lists = [
        data["itemListElement"]
        for script in tree.xpath('//script[@type="application/ld+json"]')
        for data in _ld_blobs(script.text_content() or "")
        if isinstance(data, dict)
        and data.get("@type") == "ItemList"
        and isinstance(data.get("itemListElement"), list)
    ]
    rows = []
    for entry in lists[0] if len(lists) == 1 else []:
        item = entry.get("item", entry) if isinstance(entry, dict) else None
        if not isinstance(item, dict) or item.get("@type") != "Product":
            continue
        name, offer = _clean(str(item.get("name") or "")), _single_offer(item)
        price = _ld_price(offer, "price")
        low = None if price else _ld_price(offer, "lowPrice")
        if not name or not (shown := price or low):
            continue
        text = f"{'from ' if low else ''}{shown.amount:.2f} {shown.currency}"
        text = price_label(text, None, shown.condition)
        link = item.get("url") or entry.get("url") or offer.get("url")
        href = resolve(base, link) if isinstance(link, str) else ""
        rows.append([name, text, "", stock_label(offer.get("availability")), href])
    return rows


def _in_text(row: list[str], text: str) -> bool:
    """text already has the product's name with its price close after it."""
    price = parse_price(row[1])
    return price is not None and any(
        price.amount == float(shown.replace(",", ""))
        for name in re.finditer(re.escape(row[0]), text)
        for shown in _MONEY.findall(text[name.end() : name.end() + 300])
    )


def price_table(
    html: str, base: str, text: str = "", *, product_page: bool = False
) -> Table | None:
    """The products a list page prices in its markup, for text that lost the prices.

    product_page: a JSON-LD list there names other products, so it is not read.
    """
    if "js-trade-up-item" not in html and "ItemList" not in html:
        return None
    tree = parse_html(html)
    if tree is None:
        return None
    rows = _model_cards(tree, base)
    if not rows and not product_page:
        rows = _ld_list(tree, base)
        # A longer list is not compared: that would take too long.
        if len(rows) <= 200 and all(_in_text(row, text) for row in rows):
            return None
    rows = [list(row) for row in dict.fromkeys(map(tuple, rows))]
    if not rows:
        return None
    return Table("Products and prices", ["Product", "Price", "Was", "Stock", "Link"], rows)


def unloaded_list(html: str) -> str:
    """Why a Dyson list page came without its list: a later request fills it in."""
    if "data-product-search-url" not in html:
        return ""
    tree = parse_html(html)
    results = tree.find_class("js-product-listing-results") if tree is not None else []
    if not results or any(len(node) or _clean(node.text) for node in results):
        return ""
    return "the product list, with its models and prices, is loaded later and is missing here"
