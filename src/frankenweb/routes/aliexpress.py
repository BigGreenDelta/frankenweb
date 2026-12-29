"""AliExpress item pages: variants, prices, full description and OCR text.

Item pages (/item/<id>.html) are rendered in the browser: the served HTML carries an
empty window.runParams and every product detail arrives in one JSON answer to the
page's own mtop.aliexpress.pdp.pc.query request. The full description is a separate
HTML file (DESC.pcDescUrl in that answer) on AliExpress's media CDN.

The route opens the item page in the site's browser with the UK / GBP region
cookie, keeps the page's own pdp answer, fetches the description file, and writes
everything out: title, price, rating, orders, store, shipping to the UK, every SKU
property group with its option images, every SKU combination with its price and
stock, the specifications table and the description. Sellers put much of the
description into images, so the description images are read with OCR (an OCR
DocParser, when RequestOpts.ocr asks for it) and the text goes under each image,
marked as OCR. Every description image is also listed with its OCR status.

Prices: sale prices are shown only from a load with the configured session's
login cookies present and unchanged. Guest and unknown attribution show regular
prices only.

When AliExpress answers the pdp request with its slider CAPTCHA
(FAIL_SYS_USER_VALIDATE / RGV587_ERROR and a _____tmd_____/punish URL), the route
stops the chain with a blocked result: every other step would meet the same check.
It never tries to solve or get past the check.
"""

import asyncio
import json
import re
import time
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..engines.base import (
    BrowserOpts,
    Cookies,
    EngineReply,
    ResponseMatch,
    live_cookie,
    request_cookies,
)
from ..envelope.types import (
    Block,
    ImageItem,
    Images,
    Price,
    ProductFacts,
    Table,
    VariantRow,
    Variants,
)
from ..extraction import facts
from . import ocr as ocr_mod
from ._html import image_sources, to_markdown
from .base import Need, RouteContext, RouteResult, SessionError, SessionUnreadable

NAME = "aliexpress-item"
_HOST = re.compile(r"^([a-z]{2,3}\.|www\.|m\.)?aliexpress\.(com|us)$", re.IGNORECASE)
_ITEM_PATH = re.compile(r"^/(?:item|i)/(\d{6,})\.html$", re.IGNORECASE)
PDP_API = "mtop.aliexpress.pdp.pc.query"
PUNISH = "_____tmd_____"
# ret codes of an mtop answer that mean "solve the slider first".
_BLOCK_CODES = ("FAIL_SYS_USER_VALIDATE", "RGV587_ERROR", "FAIL_SYS_ILLEGAL_ACCESS")
BLOCKED = "blocked by AliExpress anti-bot"
# Region cookie: ship to the UK, prices in GBP, English text. Not a secret.
REGION_COOKIES = (
    {"name": "aep_usuc_f", "value": "site=glo&c_tp=GBP&region=UK&b_locale=en_US"},
    {"name": "intl_locale", "value": "en_US"},
)
# How long to wait for the pdp answer once the page has loaded.
PDP_WAIT_MS = 20000
DESC_MAX_BYTES = 5 * 1024 * 1024
# The description HTML parsed: seller text, so a bounded share of it (the rest is cut
# with a warning). The parser is linear; this keeps one page's work small anyway.
DESC_PARSE_CHARS = 1_000_000
SKIP_RESOURCES = frozenset({"image", "media", "font"})

# Whose prices a sheet shows, by session state.
LOGGED_IN = "logged_in"
NO_SESSION = "none"
EXPIRED = "expired"
SESSION_ERROR = "error"
# A saved session may exist but 1Password did not give it: no logged-out answer.
SESSION_FAILED = "failed"


class PriceState(StrEnum):
    GUEST = "guest"
    SIGNED_IN = LOGGED_IN
    UNKNOWN = "unknown"
    CHALLENGE = "challenge"


def item_id(url: str) -> str | None:
    """The product id of an AliExpress item page URL, or None."""
    parts = urlparse(url)
    if not _HOST.match(parts.hostname or ""):
        return None
    found = _ITEM_PATH.match(parts.path or "")
    return found.group(1) if found else None


def canonical_url(url: str) -> str | None:
    """https://www.aliexpress.com/item/<id>.html: no tracking parameters."""
    found = item_id(url)
    return f"https://www.aliexpress.com/item/{found}.html" if found else None


# ---------------------------------------------------------------- the pdp answer


def parse_mtop(text: str) -> dict | None:
    """The JSON of an mtop answer, plain or JSONP (mtopjsonp1({...}))."""
    text = (text or "").strip()
    found = re.match(r"^[\w$.]+\((.*)\)\s*;?$", text, re.DOTALL)
    if found:
        text = found.group(1)
    try:
        value = json.loads(text)
    except ValueError, RecursionError:
        return None
    return value if isinstance(value, dict) else None


def blocked_reason(answer: dict | None) -> str | None:
    """Why an mtop answer is the anti-bot check, or None when it is not."""
    if not isinstance(answer, dict):
        return None
    ret = [str(r) for r in answer.get("ret") or []]
    codes = [r.split("::")[0] for r in ret]
    data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
    punish = PUNISH in str((data or {}).get("url") or "")
    if punish or any(c in _BLOCK_CODES for c in codes):
        code = next((c for c in codes if c in _BLOCK_CODES), "punish page")
        return f"{BLOCKED} (slider CAPTCHA on the item data request, {code})"
    return None


def pdp_result(answer: dict | None) -> dict | None:
    """The module map (SKU, PRICE, ...) of a successful pdp answer."""
    if not isinstance(answer, dict):
        return None
    if not any(str(r).startswith("SUCCESS") for r in answer.get("ret") or []):
        return None
    data = answer.get("data")
    result = data.get("result") if isinstance(data, dict) else None
    return result if isinstance(result, dict) and result else None


def _module(result: dict, name: str) -> dict:
    value = result.get(name)
    return value if isinstance(value, dict) else {}


def _https(url: Any) -> str:
    url = str(url or "").strip()
    return "https:" + url if url.startswith("//") else url


def _num(text: Any) -> float | None:
    if isinstance(text, int | float) and not isinstance(text, bool):
        return float(text)
    found = re.search(r"\d[\d,]*(?:\.\d+)?", str(text or ""))
    return float(found.group(0).replace(",", "")) if found else None


_SYMBOLS = {"GBP": "£", "USD": "US $", "EUR": "€"}


def money(value: float | None, currency: str) -> str:
    if value is None:
        return ""
    symbol = _SYMBOLS.get(currency)
    return f"{symbol}{value:,.2f}" if symbol else f"{value:,.2f} {currency}".strip()


def _price(info: Any) -> dict:
    """price / sale price / currency / discount of one skuIdStrPriceInfoMap entry."""
    if not isinstance(info, dict):
        return {}
    original = info.get("originalPrice") if isinstance(info.get("originalPrice"), dict) else {}
    original = original or {}
    currency = str(original.get("currency") or "")
    price = _num(original.get("value"))
    if price is None:
        price = _num(original.get("formatedAmount"))
    sale = _num(info.get("salePriceString"))
    if sale is None:
        sale = _num(str(info.get("salePriceLocal") or "").split("|")[0])
    out: dict[str, Any] = {"currency": currency, "price": price, "sale_price": sale}
    if info.get("discount"):
        out["discount"] = str(info["discount"])
    return out


def _options(sku: dict) -> list[dict]:
    groups = []
    for prop in sku.get("skuProperties") or []:
        if not isinstance(prop, dict):
            continue
        values = []
        for value in prop.get("skuPropertyValues") or []:
            if not isinstance(value, dict):
                continue
            name = (
                value.get("propertyValueDisplayName")
                or value.get("propertyValueDefinitionName")
                or value.get("propertyValueName")
                or ""
            )
            values.append(
                {
                    "id": str(
                        value.get("propertyValueIdLong") or value.get("propertyValueId") or ""
                    ),
                    "name": str(name).strip(),
                    "image": _https(value.get("skuPropertyImagePath")),
                }
            )
        groups.append(
            {
                "id": str(prop.get("skuPropertyId") or ""),
                "name": str(prop.get("skuPropertyName") or "").strip(),
                "values": values,
            }
        )
    return groups


def _variants(sku: dict, price_map: dict, groups: list[dict]) -> list[dict]:
    names = {(g["id"], v["id"]): v["name"] for g in groups for v in g["values"]}
    rows = []
    for path in sku.get("skuPaths") or []:
        if not isinstance(path, dict):
            continue
        picked: dict[str, str] = {}
        for pair in str(path.get("path") or "").split(";"):
            prop, _, value = pair.partition(":")
            if prop and value:
                picked[prop] = value
        options = {g["name"]: names.get((g["id"], picked.get(g["id"], "")), "") for g in groups}
        sku_id = str(path.get("skuIdStr") or path.get("skuId") or "")
        row: dict[str, Any] = {"sku_id": sku_id, "options": options}
        row.update(_price(price_map.get(sku_id)))
        stock = path.get("skuStock")
        row["stock"] = stock if isinstance(stock, int) else None
        row["available"] = bool(path.get("salable", True))
        rows.append(row)
    # Same order as the option lists on the page.
    order = {g["name"]: {v["name"]: i for i, v in enumerate(g["values"])} for g in groups}
    rows.sort(
        key=lambda r: [order[g["name"]].get(r["options"].get(g["name"], ""), 999) for g in groups]
    )
    return rows


def _bulk_price(value: Any) -> float | None:
    if isinstance(value, dict):
        for key in ("value", "amount", "formatedAmount"):
            found = _num(value.get(key))
            if found is not None:
                return found
        return None
    return _num(value)


def ladder_prices(result: dict) -> dict[str, list[dict]]:
    """Quantity prices per SKU id from LADDER_PRICE.ladderPriceViewMap. Each SKU maps
    to its tiers, lowest quantity first: quantity pieces or more cost price each."""
    view = _module(result, "LADDER_PRICE").get("ladderPriceViewMap")
    out: dict[str, list[dict]] = {}
    if not isinstance(view, dict):
        return out
    for sku_id, tiers in view.items():
        rows = []
        for tier in tiers if isinstance(tiers, list) else []:
            if not isinstance(tier, dict):
                continue
            quantity = _num(tier.get("bulkQuantity"))
            price = _bulk_price(tier.get("bulkPrice"))
            if quantity and price is not None:
                rows.append({"quantity": int(quantity), "price": price})
        if rows:
            out[str(sku_id)] = sorted(rows, key=lambda r: r["quantity"])
    return out


def _shipping(result: dict) -> list[dict]:
    out = []
    for layout in _module(result, "SHIPPING").get("deliveryLayoutInfo") or []:
        biz = layout.get("bizData") if isinstance(layout, dict) else None
        if not isinstance(biz, dict):
            continue
        free = biz.get("shippingFee") == "free"
        threshold = str(biz.get("logisticsComposeThreshold") or "").replace("￡", "£")
        out.append(
            {
                "method": str(biz.get("deliveryProviderName") or biz.get("company") or ""),
                "fee": 0.0 if free else _num(biz.get("displayAmount")),
                "currency": str(biz.get("displayCurrency") or ""),
                # "￡0.00" means there is no free-shipping threshold.
                "free_over": threshold if _num(threshold) else "",
                "eta": " - ".join(
                    d for d in (biz.get("displayEtaMinDate"), biz.get("displayEtaMaxDate")) if d
                ),
                "from": str(biz.get("shipFrom") or ""),
                "to": str(biz.get("shipToCode") or ""),
            }
        )
    return out


def item_data(result: dict, pid: str = "") -> dict:
    """The product as a plain dict, from the pdp module map."""
    sku = _module(result, "SKU")
    price = _module(result, "PRICE")
    price_map = price.get("skuIdStrPriceInfoMap") or {}
    groups = _options(sku)
    variants = _variants(sku, price_map if isinstance(price_map, dict) else {}, groups)
    ladder = ladder_prices(result)
    for variant in variants:
        variant["bulk"] = ladder.get(variant["sku_id"], [])
    rating = _module(result, "PC_RATING")
    shop = _module(result, "SHOP_CARD_PC")
    seller = shop.get("sellerInfo") if isinstance(shop.get("sellerInfo"), dict) else {}
    seller = seller or {}
    props = _module(result, "PRODUCT_PROP_PC")
    specs = [
        (str(p.get("attrName") or "").strip(), str(p.get("attrValue") or "").strip())
        for p in props.get("showedProps") or props.get("props") or []
        if isinstance(p, dict) and p.get("attrName")
    ]
    desc = _module(result, "DESC")
    guide = desc.get("instructionInfo") if isinstance(desc.get("instructionInfo"), dict) else {}
    guide = guide or {}
    title = _module(result, "PRODUCT_TITLE").get("text") or (
        _module(result, "GLOBAL_DATA").get("globalData") or {}
    ).get("subject")
    return {
        "id": str(pid or price.get("productId") or ""),
        "title": str(title or "").strip(),
        "price": _price(price.get("targetSkuPriceInfo")),
        "rating": _num(rating.get("rating")),
        "reviews": rating.get("totalValidNum")
        if isinstance(rating.get("totalValidNum"), int)
        else None,
        "sold": str(rating.get("otherText") or "").strip(),
        "store": {
            "name": str(shop.get("storeName") or "").strip(),
            "url": _https(seller.get("storeURL")),
            "facts": [
                (str(b.get("title") or "").strip(), str(b.get("value") or "").strip())
                for b in shop.get("benefitInfoList") or []
                if isinstance(b, dict)
            ],
            "opened": str(seller.get("formatOpenTime") or ""),
            "country": str(seller.get("countryCompleteName") or ""),
        },
        "images": [
            _https(u) for u in _module(result, "HEADER_IMAGE_PC").get("imagePathList") or []
        ],
        "option_groups": groups,
        "variants": variants,
        "specs": specs,
        "shipping": _shipping(result),
        "guide": {"title": str(guide.get("title") or ""), "url": _https(guide.get("mediaUrl"))}
        if guide.get("mediaUrl")
        else None,
        "desc_url": _https(desc.get("pcDescUrl")),
        "discounts": discounts(result),
    }


# ---------------------------------------------------------------- coins and coupons

# COUPON_BLOCK_PC atmosphereCode: what kind of offer the coupon line is.
_OFFER_KINDS = {
    "shopCoupon_atm": "store coupon",
    "fullPiece_atm": "multi-buy discount",
}
_MONEY = r"[£￡]\s*(\d[\d,]*(?:\.\d+)?)"
_AMOUNT_OVER = re.compile(rf"{_MONEY}\s+off\s+(?:on\s+orders\s+)?over\s+{_MONEY}", re.I)
_PERCENT_OVER = re.compile(rf"(\d+(?:\.\d+)?)%\s+off\s+(?:on\s+orders\s+)?over\s+{_MONEY}", re.I)
_PIECES = re.compile(r"buy\s+(\d+)\s+pieces?\s+get\s+(\d+(?:\.\d+)?)%\s+off", re.I)
_COINS = re.compile(r"(\d+(?:\.\d+)?)%\s+off\s+with\s+coins", re.I)


def _plain(text: Any) -> str:
    """Offer text without the page's inline HTML styling."""
    return " ".join(re.sub(r"<[^>]*>", " ", str(text or "")).replace("￡", "£").split())


def _money_value(text: str) -> float:
    return float(text.replace(",", ""))


def offer(text: str, code: str = "") -> dict:
    """One coupon line as the page shows it, with its terms when they are readable.
    amount: money off; percent: percent off; min_spend: in the page currency;
    min_pieces: pieces to buy. A line with no readable terms is never applied."""
    out: dict[str, Any] = {"text": text, "kind": _OFFER_KINDS.get(code, "")}
    if found := _AMOUNT_OVER.search(text):
        out["amount"] = _money_value(found[1])
        out["min_spend"] = _money_value(found[2])
    elif found := _PERCENT_OVER.search(text):
        out["percent"] = float(found[1])
        out["min_spend"] = _money_value(found[2])
    elif found := _PIECES.search(text):
        out["min_pieces"] = int(found[1])
        out["percent"] = float(found[2])
    if not out["kind"]:
        lowered = code.lower()
        out["kind"] = (
            "coupon code"
            if "code" in lowered
            else "AliExpress coupon"
            if "platform" in lowered
            else "store coupon"
            if "shop" in lowered or "store" in lowered
            else "offer"
        )
    return out


def discounts(result: dict) -> dict:
    """Coins and coupons the signed-in page carries: COUPON_BLOCK_PC's coupon lines
    and PRICE_EXTEND's "Extra N% off with coins". Only what the page states."""
    block = _module(result, "COUPON_BLOCK_PC")
    offers = []
    if not block.get("hideCouponBlock"):
        for view in block.get("upperCouponBlockViewList") or []:
            if not isinstance(view, dict):
                continue
            text = _plain(view.get("text"))
            if text:
                offers.append(offer(text, str(view.get("atmosphereCode") or "")))
    coins: dict[str, Any] | None = None
    for view in _module(result, "PRICE_EXTEND").get("priceExtendViews") or []:
        text = _plain(view.get("content")) if isinstance(view, dict) else ""
        if found := _COINS.search(text):
            coins = {"text": text, "percent": float(found[1])}
            break
    return {"offers": offers, "coins": coins}


def after_discounts(price: float | None, found: dict | None) -> dict | None:
    """The price of one piece after the coupons that apply to it and then coins.

    One offer per kind (the biggest saving): a store coupon and an AliExpress coupon
    can add up, two store coupons cannot. Offers that need more pieces or a spend
    above this price are listed as not applied. None when the page shows nothing."""
    found = found or {}
    offers, coins = found.get("offers") or [], found.get("coins")
    if price is None or not (offers or coins):
        return None
    best: dict[str, tuple[float, dict]] = {}
    skipped = []
    for o in offers:
        if o.get("min_pieces") and o["min_pieces"] > 1:
            skipped.append((o, f"needs {o['min_pieces']} pieces"))
            continue
        if "amount" not in o and "percent" not in o:
            skipped.append((o, "terms not readable"))
            continue
        if o.get("min_spend") is not None and price < o["min_spend"]:
            skipped.append((o, "minimum spend not reached by one piece"))
            continue
        saving = o["amount"] if "amount" in o else round(price * o["percent"] / 100, 2)
        if o["kind"] not in best or saving > best[o["kind"]][0]:
            if o["kind"] in best:
                skipped.append((best[o["kind"]][1], f"another {o['kind']} saves more"))
            best[o["kind"]] = (saving, o)
        else:
            skipped.append((o, f"another {o['kind']} saves more"))
    applied = []
    total = price
    for saving, o in best.values():
        saving = min(saving, total)
        total = round(total - saving, 2)
        applied.append((o, saving))
    coin_saving = None
    if coins:
        coin_saving = round(total * coins["percent"] / 100, 2)
        total = round(total - coin_saving, 2)
    return {
        "price": total,
        "applied": applied,
        "coins": (coins, coin_saving) if coins else None,
        "skipped": skipped,
    }


COLLECT = "collect the coupon on the page first"


def _offer_name(o: dict, currency: str, applied: bool = False) -> str:
    notes = [f"min spend {money(o['min_spend'], currency)}"] if o.get("min_spend") else []
    if applied and "coupon" in o["kind"]:
        notes.append(COLLECT)
    return f'{o["kind"]} "{o["text"]}"' + (f" ({', '.join(notes)})" if notes else "")


def discount_text(base: float, after: dict, currency: str) -> str:
    """ "£123.95 for one piece: £131.19 minus £0.72 store coupon ... minus £6.52 coins"."""
    steps = [money(base, currency)]
    steps += [
        f"minus {money(s, currency)} {_offer_name(o, currency, applied=True)}"
        for o, s in after["applied"]
    ]
    if after["coins"]:
        coins, saving = after["coins"]
        steps.append(
            f'minus {money(saving, currency)} in coins ("{coins["text"]}", needs enough coins)'
        )
    text = f"{money(after['price'], currency)} for one piece: {' '.join(steps)}"
    if after["skipped"]:
        text += ". Not applied: " + "; ".join(
            f"{_offer_name(o, currency)} ({why})" for o, why in after["skipped"]
        )
    return text


# ---------------------------------------------------------------- prices by session


def shown_price(p: dict, logged_in: bool) -> tuple[float | None, float | None]:
    """(price to show, struck-out price) for one price dict.

    Logged in: the sale price is the owner's own price, the original is struck out
    when higher. Logged out: the sale price is a new shopper's welcome deal, never
    shown; the regular price stands alone."""
    price, sale = p.get("price"), p.get("sale_price")
    if not logged_in:
        return (price if price is not None else None), None
    if sale is not None and price is not None and sale < price:
        return sale, price
    return (sale if sale is not None else price), None


def session_line(state: str | None, why: str = "", *, search: bool = False) -> str:
    """The sheet's first line: whose prices these are. `search` words it for the
    search sheet, which keeps welcome deals in their own Deal column."""
    if state == LOGGED_IN:
        return (
            "- **Prices:** your own, logged in with your AliExpress session. "
            '"Your price" is what you pay for one piece; "Bulk" is the price per piece '
            "from the quantity shown."
        )
    regular = (
        "Price is the sale price any shopper pays; welcome or new-shopper deals "
        "appear only in the Deal column"
        if search
        else "regular prices only: AliExpress shows logged-out visitors new-shopper "
        "(welcome deal) sale prices, and this sheet leaves them out"
    )
    reason = f" ({why})" if why else ""
    relogin = " Log in again with site-login on a desktop." if why else ""
    if state == PriceState.UNKNOWN:
        only = regular if search else "regular prices only"
        return f"- **Prices:** attribution unknown{reason}, {only}.{relogin}"
    if state == PriceState.GUEST:
        return f"- **Prices:** guest prices{reason}, {regular}.{relogin}"
    if state == EXPIRED:
        return (
            f"- **Prices:** your AliExpress session has expired or was not accepted{reason}, "
            f"so this is the logged-out sheet with {regular}. Log in again with site-login "
            "on a desktop."
        )
    if state == SESSION_ERROR:
        return (
            f"- **Prices:** the AliExpress session could not be read{reason}, so this is the "
            f"logged-out sheet with {regular}."
        )
    if state == NO_SESSION:
        return (
            "- **Prices:** logged out (no AliExpress session on this server), "
            f"guest prices, {regular}. "
            "Log in with site-login on a desktop."
        )
    return ""


# ---------------------------------------------------------------- description


def _seller_asset(url: str) -> bool:
    """Only HTTPS assets on the two AliExpress CDNs, with no userinfo or port."""
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(
        re.fullmatch(
            r"(?:[a-z0-9-]+\.)+(?:alicdn|aliexpress-media)\.com", parts.netloc, re.I | re.ASCII
        )
    )


def description_images(html: str | None) -> list[str]:
    """Image URLs of the description, in page order, without repeats."""
    return [u for u in image_sources(html) if u.startswith("http")]


def description_markdown(
    html: str | None,
    ocr_texts: dict[str, list[str]] | None = None,
    ocr_skipped: dict[str, str] | None = None,
) -> str:
    """The description HTML as Markdown, each image on its own line with its OCR text.
    Linear in the HTML (one parser pass, no regex over the output)."""
    if not html:
        return ""
    ocr_texts = ocr_texts or {}
    ocr_skipped = ocr_skipped or {}

    written: set[str] = set()

    def after(url: str) -> str:
        # A repeated thumbnail must not duplicate a whole banner's recognised text.
        if url in written:
            return ""
        written.add(url)
        lines = ocr_texts.get(url)
        if lines:
            quoted = "\n".join(f"> {line}" for line in lines)
            return f"> **OCR text from this image** (machine-read):\n>\n{quoted}\n\n"
        if url in ocr_texts:
            return "> **OCR:** no text found in this image.\n\n"
        if url in ocr_skipped:
            return f"> **OCR skipped:** {ocr_skipped[url]}.\n\n"
        return ""

    return to_markdown(html, images=True, after_image=after)


def image_status(urls: list[str], texts: dict, skipped: dict, ocr_on: bool = True) -> list[dict]:
    """Every description image with what OCR made of it, in page order."""
    out = []
    for index, url in enumerate(urls, 1):
        lines = texts.get(url)
        if not ocr_on:
            status, note = "not read", "OCR off for this crawl"
        elif lines:
            status, note = "read", f"{len(lines)} line{'s' if len(lines) != 1 else ''}"
        elif url in texts:
            status, note = "read", "no text found"
        else:
            status, note = "not read", skipped.get(url, "not read")
        out.append({"n": index, "url": url, "ocr": status, "note": note})
    return out


def image_list_markdown(images: list[dict]) -> str:
    """The numbered list of every description image and its OCR status."""
    if not images:
        return ""
    unread = sum(1 for i in images if i["ocr"] != "read")
    lines = [f"## Description images ({len(images)})", ""]
    if unread:
        lines += [f"{unread} not read by OCR here; open those URLs to read them.", ""]
    for i in images:
        mark = "OCR read" if i["ocr"] == "read" else "OCR skipped"
        lines.append(f"{i['n']}. {i['url']} - {mark}: {i['note']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- Markdown


def _cell(text: Any) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ").strip()


def _price_text(p: dict, logged_in: bool) -> str:
    cur = p.get("currency") or ""
    price, was = shown_price(p, logged_in)
    if was is not None:
        extra = f", {p['discount']}" if p.get("discount") else ""
        return f"{money(price, cur)} (was {money(was, cur)}{extra})"
    return money(price, cur)


def bulk_text(bulk: list[dict], currency: str) -> str:
    """ "£5.11 each - £10.22 for 2": the first quantity tier."""
    if not bulk:
        return ""
    tier = bulk[0]
    qty, price = tier["quantity"], tier["price"]
    return f"{money(price, currency)} each - {money(price * qty, currency)} for {qty}"


def item_markdown(
    item: dict,
    url: str,
    description: str = "",
    ocr_note: str = "",
    session: str | None = None,
    session_why: str = "",
) -> str:
    logged_in = session == LOGGED_IN
    lines = [f"# {item.get('title') or 'AliExpress item ' + str(item.get('id'))}", ""]
    head = session_line(session, session_why)
    if head:
        lines.append(head)
    variants = item.get("variants") or []
    price = _price_text(item.get("price") or {}, logged_in)
    shown = [shown_price(v, logged_in)[0] for v in variants]
    shown = [s for s in shown if s is not None]
    cur = (item.get("price") or {}).get("currency") or (
        variants[0].get("currency", "") if variants else ""
    )
    if len(set(shown)) > 1:
        span = (
            f"{money(min(shown), cur)} - {money(max(shown), cur)} across {len(variants)} variants"
        )
        price = f"{price}; {span}" if price else span
    if price:
        lines.append(f"- **Price:** {price} ({cur})" if cur else f"- **Price:** {price}")
    if logged_in:
        lines.append(discount_line(item, cur))
    rating = []
    if item.get("rating"):
        rating.append(f"{item['rating']:.1f}/5")
    if item.get("reviews"):
        rating.append(f"{item['reviews']:,} reviews")
    elif item.get("reviews") == 0:
        rating.append("no reviews yet")
    if item.get("sold"):
        rating.append(item["sold"])
    if rating:
        lines.append(f"- **Rating:** {', '.join(rating)}")
    store = item.get("store") or {}
    if store.get("name"):
        label = f"[{store['name']}]({store['url']})" if store.get("url") else store["name"]
        # "# sold in 180 days" puts the value in place of the "#".
        facts = [
            t.replace("#", v).strip() if "#" in t else f"{t}: {v}"
            for t, v in store.get("facts") or []
            if v
        ]
        if store.get("opened"):
            facts.append(f"open since {store['opened']}")
        lines.append(f"- **Store:** {label}" + (f" ({'; '.join(facts)})" if facts else ""))
    for ship in item.get("shipping") or []:
        lines.append(shipping_line(ship))
    if len(variants) == 1:
        only = variants[0]
        if logged_in and only.get("bulk"):
            lines.append(f"- **Bulk:** {bulk_text(only['bulk'], only.get('currency') or '')}")
        if not only.get("available"):
            lines.append("- **Stock:** sold out")
        elif only.get("stock") is not None:
            lines.append(f"- **Stock:** {only['stock']:,} available")
    if item.get("guide"):
        g = item["guide"]
        lines.append(f"- **{g.get('title') or 'Item guide'}:** {g['url']}")
    lines.append(f"- **Page:** {url}")

    images = item.get("images") or []
    if images:
        lines += ["", f"## Images ({len(images)})", "", *[f"- {u}" for u in images]]

    groups = [g for g in item.get("option_groups") or [] if g.get("values")]
    if groups:
        noun = "group" if len(groups) == 1 else "groups"
        lines += ["", f"## Options ({len(groups)} {noun}, {len(variants)} combinations)"]
        for group in groups:
            lines += ["", f"### {group['name']} ({len(group['values'])})", ""]
            for value in group["values"]:
                image = f" - image: {value['image']}" if value.get("image") else ""
                lines.append(f"- {value['name']}{image}")
    if variants and (groups or len(variants) > 1):
        names = [g["name"] for g in groups]
        has_bulk = logged_in and any(v.get("bulk") for v in variants)
        heads = [*names, "Your price (logged in)" if logged_in else "Price (regular)"]
        has_after = logged_in and has_discounts(item)
        if has_after:
            heads.append("After coins/coupons")
        if logged_in:
            heads.append("Was")
        if has_bulk:
            heads.append("Bulk (logged in)")
        heads += ["Discount"] if logged_in else []
        heads += ["Stock", "SKU"]
        lines += [
            "",
            f"## Variants ({len(variants)})",
            "",
            "| " + " | ".join(heads) + " |",
            "|" + "---|" * len(heads),
        ]
        for v in variants:
            stock = v.get("stock")
            stock_text = (
                "sold out"
                if not v.get("available")
                else (f"{stock:,}" if stock is not None else "")
            )
            cur_v = v.get("currency") or ""
            price_v, was_v = shown_price(v, logged_in)
            cells = [*[v["options"].get(n, "") for n in names], money(price_v, cur_v)]
            if has_after:
                after_v = after_discounts(price_v, item.get("discounts"))
                cells.append(money(after_v["price"], cur_v) if after_v else "")
            if logged_in:
                cells.append(money(was_v, cur_v))
            if has_bulk:
                cells.append(bulk_text(v.get("bulk") or [], cur_v))
            if logged_in:
                cells.append(v.get("discount") or "")
            cells += [stock_text, v.get("sku_id") or ""]
            lines.append("| " + " | ".join(_cell(c) for c in cells) + " |")
        if variants[0].get("currency"):
            lines += ["", f"Prices in {variants[0]['currency']}."]

    specs = item.get("specs") or []
    if specs:
        lines += ["", "## Specifications", "", "| Name | Value |", "|---|---|"]
        lines += [f"| {_cell(k)} | {_cell(v)} |" for k, v in specs]

    lines += ["", "## Description", ""]
    if ocr_note:
        lines += [ocr_note, ""]
    lines.append(description or "(the seller's description could not be loaded)")
    return "\n".join(lines).strip() + "\n"


def has_discounts(item: dict) -> bool:
    found = item.get("discounts") or {}
    return bool(found.get("offers") or found.get("coins"))


def head_price(item: dict, logged_in: bool) -> float | None:
    """The item's own price, else its lowest variant price."""
    price, _ = shown_price(item.get("price") or {}, logged_in)
    if price is None:
        shown = [shown_price(v, logged_in)[0] for v in item.get("variants") or []]
        price = min((s for s in shown if s is not None), default=None)
    return price


def discount_line(item: dict, currency: str) -> str:
    """The signed-in price after the page's coins and coupons, or that it has none."""
    base = head_price(item, logged_in=True)
    after = after_discounts(base, item.get("discounts"))
    if not has_discounts(item):
        return "- **Coins and coupons:** none shown on the page for this item."
    if base is None or after is None:
        return "- **Coins and coupons:** the page shows offers, but no price to apply them to."
    return f"- **Price after coins and coupons:** {discount_text(base, after, currency)}"


def shipping_line(ship: dict) -> str:
    fee = "free" if ship.get("fee") == 0 else money(ship.get("fee"), ship.get("currency") or "")
    bits = [
        b for b in (fee, f"free over {ship['free_over']}" if ship.get("free_over") else "") if b
    ]
    when = f", delivery {ship['eta']}" if ship.get("eta") else ""
    origin = f", from {ship['from']}" if ship.get("from") else ""
    to = ship.get("to") or "UK"
    method = ship.get("method") or "standard"
    return f"- **Shipping to {to}:** {method}: {', '.join(bits) or 'price not shown'}{when}{origin}"


def _discount_attributes(item: dict, currency: str) -> dict[str, str]:
    label, _, text = discount_line(item, currency).removeprefix("- **").partition(":** ")
    return {label: text}


def item_blocks(item: dict, logged_in: bool, images: list[dict], texts: dict) -> list[Block]:
    """Typed blocks: product facts, variants, specifications, description images."""
    blocks: list[Block] = []
    variants = item.get("variants") or []
    head_price, _ = shown_price(item.get("price") or {}, logged_in)
    cur = (item.get("price") or {}).get("currency") or (
        variants[0].get("currency", "") if variants else ""
    )
    availability = ""
    if len(variants) == 1:
        only = variants[0]
        if not only.get("available"):
            availability = "sold out"
        elif only.get("stock") is not None:
            availability = f"{only['stock']} available"
    shipping = item.get("shipping") or []
    blocks.append(
        ProductFacts(
            price=Price(head_price, cur) if head_price is not None and cur else None,
            rating=item.get("rating"),
            availability=availability,
            seller=(item.get("store") or {}).get("name", ""),
            delivery=shipping_line(shipping[0]).split(":** ", 1)[-1] if shipping else "",
            attributes=_discount_attributes(item, cur) if logged_in else None,
        )
    )
    groups = [g for g in item.get("option_groups") or [] if g.get("values")]
    if variants:
        rows = []
        for v in variants:
            price, was = shown_price(v, logged_in)
            vcur = v.get("currency") or cur
            stock = v.get("stock")
            rows.append(
                VariantRow(
                    options=dict(v.get("options") or {}),
                    sku=v.get("sku_id") or "",
                    price=Price(price, vcur) if price is not None and vcur else None,
                    was=Price(was, vcur) if was is not None and vcur else None,
                    availability="sold out"
                    if not v.get("available")
                    else (f"{stock} in stock" if stock is not None else "available"),
                )
            )
        blocks.append(Variants([g["name"] for g in groups], rows))
    specs = item.get("specs") or []
    if specs:
        blocks.append(Table("Specifications", ["Name", "Value"], [[k, v] for k, v in specs]))
    if images:
        blocks.append(
            Images(
                [
                    ImageItem(
                        i["url"],
                        f"description image {i['n']}",
                        "\n".join(texts.get(i["url"]) or []),
                    )
                    for i in images
                ]
            )
        )
    return blocks


# ---------------------------------------------------------------- loading


def _product_request(url: str, pid: str) -> dict | None:
    """Region and identity from one request to the product API."""
    parts = urlparse(url)
    if (
        parts.scheme != "https"
        or parts.netloc.lower() != "acs.aliexpress.com"
        or parts.path.rstrip("/") != f"/h5/{PDP_API}/1.0"
        or parts.params
    ):
        return None
    values = parse_qs(parts.query, keep_blank_values=True).get("data", [])
    if len(values) != 1:
        return None
    try:
        data = json.loads(values[0])
    except ValueError, RecursionError:
        return None
    if not isinstance(data, dict) or str(data.get("productId")) != pid:
        return None
    if "itemId" in data and str(data["itemId"]) != pid:
        return None
    keys = (("country", "country"), ("_currency", "currency"), ("_lang", "lang"))
    return {name: str(data[key]) for key, name in keys if data.get(key)}


def _product_matches(result: dict, pid: str) -> bool:
    price = _module(result, "PRICE")
    if str(price.get("productId")) != pid:
        return False
    glob = _module(_module(result, "GLOBAL_DATA"), "globalData")
    for source in (result, glob, price, _module(result, "SKU")):
        for key in ("productId", "itemId", "productIdStr", "itemIdStr"):
            if key in source and str(source[key]) != pid:
                return False
    title = _module(result, "PRODUCT_TITLE").get("text") or glob.get("subject")
    if not isinstance(title, str) or not title.strip():
        return False
    skus = _module(result, "SKU").get("skuPaths")
    return bool(_module(price, "targetSkuPriceInfo") or (isinstance(skus, list) and skus))


def page_blocked(final_url: str, html: str) -> str | None:
    """Why the item page itself is the CAPTCHA page, or None."""
    text = (html or "")[:20000].lower()
    if PUNISH in (final_url or "") or (PUNISH in text and ("captcha" in text or "slide" in text)):
        return f"{BLOCKED} (slider CAPTCHA instead of the item page)"
    return None


@dataclass
class Load:
    answer: dict | None
    problem: str | None
    status: int | None
    region: dict = field(default_factory=dict)
    price_state: PriceState = PriceState.UNKNOWN
    product_url: str = ""
    auth_rejected: bool = False


def login_destination(url: str) -> bool:
    parts = urlparse(url)
    return parts.scheme == "https" and parts.hostname in {
        "login.aliexpress.com",
        "login.aliexpress.us",
    }


def outcome(reply: EngineReply, pid: str) -> Load:
    """Keep the first valid product response and its own request evidence."""
    status = reply.http_status
    blocked = page_blocked(reply.final_url, reply.html)
    if blocked:
        return Load(None, blocked, status, price_state=PriceState.CHALLENGE)
    if login_destination(reply.final_url):
        return Load(None, None, status, auth_rejected=True)
    if reply.status != "ok" or status != 200:
        return Load(None, None, status)
    final = urlparse(reply.final_url)
    if (
        final.scheme != "https"
        or final.netloc.lower() != "www.aliexpress.com"
        or item_id(reply.final_url) != pid
    ):
        return Load(None, "unexpected item destination", status)
    problem = None
    product = None
    auth_rejected = False
    for c in reply.captured:
        if PUNISH in c.url:
            blocked = f"{BLOCKED} (slider CAPTCHA page)"
            continue
        region = _product_request(c.url, pid)
        if region is None:
            continue
        answer = parse_mtop(c.body.decode("utf-8", "replace"))
        if reason := blocked_reason(answer):
            blocked = reason
            continue
        ret = answer.get("ret") if answer else None
        if isinstance(ret, list) and any(
            isinstance(code, str) and code.partition("::")[0] == "FAIL_SYS_SESSION_EXPIRED"
            for code in ret
        ):
            auth_rejected = True
        if c.status != 200:
            continue
        result = pdp_result(answer)
        if product is None and result and _product_matches(result, pid):
            product = Load(answer, None, status, region, product_url=c.url.partition("?")[0])
        elif answer is not None:
            problem = "the item data request failed or returned unrelated data"
    if blocked:
        return Load(None, blocked, status, price_state=PriceState.CHALLENGE)
    return product or Load(None, problem, status, auth_rejected=auth_rejected)


def _login_marker(cookies: Cookies) -> bool:
    """An alias can accept any live cookie. Require AliExpress login evidence too."""
    return bool(_login_markers(cookies))


def _login_markers(cookies: Cookies) -> set[tuple[str, str]]:
    """Compare the opaque login cookie and login ID in memory across the load."""
    markers = set()
    for cookie in cookies:
        value = cookie.get("value")
        if not isinstance(value, str) or not value.strip():
            continue
        if cookie.get("name") == "_hvn_login":
            markers.add(("_hvn_login", value))
        if cookie.get("name") == "xman_us_t":
            ids = parse_qs(value, keep_blank_values=True).get("x_lid", [])
            if len(ids) == 1 and ids[0].strip():
                markers.add(("x_lid", ids[0]))
    return markers


def _site_cookies(cookies: Cookies) -> Cookies:
    """The route always opens the .com site, even for a .us item link."""
    return [
        c
        for c in cookies
        if live_cookie(c)
        and re.fullmatch(
            r"\.?(?:[a-z0-9-]+\.)*aliexpress\.com", str(c.get("domain", "")), re.I | re.ASCII
        )
    ]


def _with_region(cookies: Cookies) -> Cookies:
    """The session's cookies plus the UK / GBP region cookies where the session has
    none of its own: never overwrite a cookie of the user's."""
    have = {c.get("name") for c in cookies}
    region = [
        dict(c, domain=".aliexpress.com", path="/") for c in REGION_COOKIES if c["name"] not in have
    ]
    return [*cookies, *region]


async def load_session(ctx: RouteContext) -> tuple[Cookies | None, str, str]:
    """Select live AliExpress cookies scoped to this page, or label the guest load."""
    store, name = ctx.sessions, ctx.session
    if isinstance(ctx.resolved, SessionUnreadable):  # the session list could not be read
        return None, SESSION_FAILED, str(ctx.resolved)
    if store is None or not name or not store.configured(name):
        return None, NO_SESSION, ""
    try:
        session = await ctx.load_session()
    except SessionUnreadable as exc:
        return None, SESSION_FAILED, str(exc)
    except SessionError as exc:
        return None, SESSION_ERROR, str(exc)
    if session is None:
        return None, SESSION_ERROR, ""
    if session.state != "logged_in":
        return None, EXPIRED, session.why
    cookies = request_cookies(ctx.url, _site_cookies(store.cookies_for(session, ctx.url) or []))
    if not _login_marker(cookies):
        return None, EXPIRED, "no login cookie for this page"
    return cookies, LOGGED_IN, ""


def session_failed(ctx: RouteContext, why: str) -> RouteResult:
    """Stop at once: a logged-out load would show new-shopper prices as if they were
    the owner's, and could run to the deadline for nothing."""
    return RouteResult(
        "final",
        ctx.browser_id,
        reason=f"the AliExpress session could not be read ({why}), so the page was not loaded",
        no_cache=True,
    )


class DescriptionBlocked(Exception):
    pass


class AliExpressRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"browser"})

    def __init__(self, limits: ocr_mod.Limits | None = None) -> None:
        self.limits = limits

    def target(self, url: str) -> str | None:
        return canonical_url(url)

    async def _load(self, ctx: RouteContext, cookies: Cookies | None) -> Load:
        assert ctx.browser is not None  # needs browser: the runner checks
        after: list[Cookies] = []

        async def keep_cookies(page: Any) -> None:
            if cookies is not None:
                after.append(await page.context.cookies())

        opts = BrowserOpts(
            timeout_s=ctx.timeout_s,
            wait=ctx.opts.wait,
            cookies=_with_region(cookies or []),
            capture=(ResponseMatch(PDP_API, ""), ResponseMatch(PUNISH, "")),
            capture_ms=PDP_WAIT_MS,
            capture_any=True,
            skip_resources=SKIP_RESOURCES,
        )
        reply = await ctx.run_page(opts, keep_cookies, authenticated=bool(cookies))
        # A valid product and a slider may arrive in the same capture batch.
        # Inspect every capture before accepting a product or reading seller assets.
        if (
            reply.status == "blocked"
            or reply.cloudflare_challenge
            or reply.http_status in (403, 429, 503)
            or (ctx.opts.stop_on_block and any(c.status in (403, 429, 503) for c in reply.captured))
        ):
            return Load(None, BLOCKED, reply.http_status, price_state=PriceState.CHALLENGE)
        load = outcome(reply, item_id(ctx.url) or "")
        if load.answer is None:
            return load
        if cookies is None:
            load.price_state = PriceState.GUEST
            return load
        if ctx.sessions and after:
            # A site-wide login marker can be host-only or restricted to /login.
            # Require evidence applicable to both requests, before and after the load.
            sent = request_cookies(load.product_url, cookies)
            remaining = request_cookies(
                load.product_url, request_cookies(reply.final_url, _site_cookies(after[0]))
            )
            before_markers = _login_markers(sent)
            after_markers = _login_markers(remaining)
            if not before_markers or not after_markers:
                load.problem = "the login cookie was missing or expired"
            elif not (
                ctx.sessions.logged_in(ctx.session, sent)
                and ctx.sessions.logged_in(ctx.session, remaining)
            ):
                load.problem = "the stored AliExpress session was not accepted"
            elif before_markers == after_markers:
                load.price_state = PriceState.SIGNED_IN
        return load

    async def _description(self, ctx: RouteContext, url: str) -> str | None:
        if not _seller_asset(url) or ctx.fetcher is None:
            return None
        try:
            reply = await ctx.get(url, raw=True, max_bytes=DESC_MAX_BYTES, follow_redirects=False)
        except Exception:  # noqa: BLE001 - the rest of the page still stands
            return None
        body = reply.raw if reply.raw is not None else reply.html.encode()
        if (
            reply.status == "blocked"
            or (ctx.opts.stop_on_block and reply.http_status in (403, 429, 503))
            or page_blocked(reply.final_url, body[:20000].decode("utf-8", "replace"))
        ):
            raise DescriptionBlocked
        if reply.status != "ok" or reply.http_status != 200:
            return None
        return body.decode("utf-8", "replace") if body else None

    async def _ocr(
        self, ctx: RouteContext, images: list[str], deadline: float
    ) -> tuple[dict, dict, float]:
        if ctx.ocr is None or ctx.fetcher is None:
            return {}, {u: "OCR engine not installed" for u in images}, 0.0
        limits = self.limits or ocr_mod.Limits.from_env()
        # Cancellation stops awaiting the executor but cannot stop its thread.
        # Give the recogniser the time remaining after page and description loads.
        remaining = max(0.0, deadline - time.monotonic())
        # Leave time to render the item even if every image runs out of time.
        reserve = min(1.0, remaining / 3)
        limits = replace(limits, budget_s=min(limits.budget_s, remaining - reserve))

        async def download(url: str) -> bytes | None:
            if not _seller_asset(url):
                return None
            reply = await ctx.get(
                url, raw=True, max_bytes=limits.max_bytes + 1, follow_redirects=False
            )
            if (
                reply.status != "ok"
                or reply.http_status != 200
                or reply.raw is None
                or len(reply.raw) > limits.max_bytes
            ):
                return None
            return reply.raw

        res = await ocr_mod.read_images(images, download, ctx.ocr, limits)
        return res.texts, res.skipped, res.seconds

    async def run(self, ctx: RouteContext) -> RouteResult:
        deadline = time.monotonic() + ctx.timeout_s
        pid = item_id(ctx.url) or ""
        cookies, state, why = await load_session(ctx)
        if state == SESSION_FAILED:
            return session_failed(ctx, why)
        try:
            load = await self._load(ctx, cookies)
        except Exception as exc:  # noqa: BLE001 - the type only: never a cookie
            which = "logged-in" if cookies is not None else "logged-out"
            return RouteResult(
                "final",
                ctx.browser_id,
                no_cache=True,
                reason=f"the {which} page load failed ({type(exc).__name__})",
            )
        result = pdp_result(load.answer)
        if result is None:
            blocked = load.price_state == PriceState.CHALLENGE or load.auth_rejected
            if load.auth_rejected and cookies:
                ctx.reject_session()
            code = load.status
            reason = (
                "slider CAPTCHA"
                if load.price_state == PriceState.CHALLENGE
                else "login required"
                if load.auth_rejected
                else "item data request failed"
                if load.problem
                else f"HTTP {code}"
                if code and code >= 400
                else "the page sent no item data"
            )
            # Always final: a CAPTCHA would meet every other step too, a failed
            # logged-in load is never replaced by a logged-out sheet, and any other
            # step would return the logged-out page with its new-shopper prices.
            return RouteResult(
                "final",
                ctx.browser_id,
                reason=reason,
                block=blocked,
                no_cache=True,
                warnings=[load.problem] if load.problem else [],
            )
        item = item_data(result, pid)
        if load.price_state == PriceState.SIGNED_IN and not any(
            shown_price(price, logged_in=True)[0] is not None or price.get("bulk")
            for price in (item["price"], *item["variants"])
        ):
            load.price_state = PriceState.UNKNOWN
        if cookies is not None:
            state, why = load.price_state, load.problem or ""
        elif state == EXPIRED:
            state, why = PriceState.UNKNOWN, why or "the stored AliExpress session was not accepted"
        no_cache = state in (SESSION_ERROR, PriceState.UNKNOWN)
        logged_in = state == PriceState.SIGNED_IN
        warnings = []
        try:
            desc_html = await self._description(ctx, item["desc_url"])
        except DescriptionBlocked:
            return RouteResult(
                "final", ctx.fetcher_id, reason="description blocked", block=True, no_cache=True
            )
        if desc_html is None:
            warnings.append("the seller's description could not be loaded")
        if desc_html and ctx.mask:
            desc_html = await asyncio.to_thread(ctx.mask, desc_html)
        if desc_html is not None and len(desc_html) > DESC_PARSE_CHARS:
            desc_html = desc_html[:DESC_PARSE_CHARS]
            warnings.append(f"the seller's description was cut at {DESC_PARSE_CHARS:,} characters")
        # Off the event loop: other requests go on while a long description is parsed.
        images = await asyncio.to_thread(description_images, desc_html)
        texts: dict = {}
        skipped: dict = {}
        note = ""
        if images and ctx.opts.ocr:
            texts, skipped, _seconds = await self._ocr(ctx, images, deadline)
            timed_out = sum("OCR time budget" in why for why in skipped.values())
            if timed_out:
                warnings.append(f"OCR time budget reached, skipped {timed_out} images")
            read = sum(1 for u in images if u in texts)
            note = (
                f"OCR: {read} of {len(images)} description images read on this server "
                "(text under each image, marked OCR; every image is listed under "
                "Description images)."
            )
        elif images:
            note = "OCR: off for this crawl; every image is listed under Description images."
        description = await asyncio.to_thread(description_markdown, desc_html, texts, skipped)
        listed = image_status(images, texts, skipped, ocr_on=ctx.opts.ocr)
        if listed:
            description += "\n\n" + image_list_markdown(listed)
        region = load.region
        if region and region.get("currency") not in (None, "GBP"):
            warnings.append(f"region not applied: the page asked in {region.get('currency')}")
        blocks = item_blocks(item, logged_in, listed, texts)
        for block in blocks:
            if isinstance(block, (ProductFacts, Variants)):
                block.prices = session_line(state, why).removeprefix("- **Prices:** ")
        return RouteResult(
            "ok",
            ctx.browser_id,
            title=item["title"],
            markdown=item_markdown(item, ctx.url, description, note, state, why),
            blocks=blocks,
            warnings=warnings,
            final_url=ctx.url,
            no_cache=no_cache,
            cache_variant="session" if logged_in else "",
            evidence=facts(
                identity=item["title"],
                variant=item["variants"][0]["sku_id"] if len(item["variants"]) == 1 else None,
            ),
        )
