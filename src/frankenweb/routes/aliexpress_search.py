"""Read product cards from the AliExpress search page's embedded Dida state."""

import asyncio
import html
import json
import math
import re
import unicodedata
from dataclasses import asdict
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from ..engines.base import BrowserOpts, Cookies, ResponseMatch, request_cookies
from ..envelope.render import block_markdown
from ..envelope.types import LinkItem, Links, Table
from . import aliexpress as ae
from .base import Need, RouteContext, RouteResult

NAME = "aliexpress-search"
_PATH = re.compile(r"/w/wholesale-([^/\\]+)\.html", re.I)
_STATE = re.compile(r"window\._dida_config_\._init_data_\s*=")
_SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script\s*>", re.I | re.S)
_ITEMS = re.compile(r'"itemList"\s*:\s*\{\s*"content"\s*:\s*(?=\[)')
_WELCOME = re.compile(r"welcome|new.?(?:shopper|user|comer|buyer)|first.?order", re.I)
_SHIP = re.compile(r"shipping|delivery", re.I)
_COLUMNS = ["Item ID", "Link", "Title", "Price", "Deal", "Sold", "Rating", "Store", "Shipping"]


def _target(url: str) -> str | None:
    parts = urlsplit(url)
    path = unquote(parts.path)
    if not ae._HOST.fullmatch(parts.hostname or "") or not _PATH.fullmatch(path):
        return None
    return urlunsplit(("https", "www.aliexpress.com", parts.path, parts.query, ""))


def _products(html: str) -> list | None:
    for script in _SCRIPT.finditer(html):
        source = script[1]
        if not _STATE.search(source):
            continue
        # The surrounding script contains JavaScript. Decode only the JSON array
        # belonging to the search module, before the generic page converter runs.
        for match in _ITEMS.finditer(source):
            try:
                items, _ = json.JSONDecoder().raw_decode(source, match.end())
            except ValueError, RecursionError:
                continue
            if isinstance(items, list):
                return items
    return None


def _text(value: Any) -> str:
    if isinstance(value, str) or type(value) in (int, float):
        return " ".join(str(value).split())[:512]
    return ""


def _amount(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < math.inf:
        return value
    return None


def _cents(value: Any) -> float | None:
    """A utLogMap amount: a string of minor units ("111632") in the display currency."""
    text = _text(value)
    return int(text) / 100 if re.fullmatch(r"[0-9]{1,12}", text) else None


def _point_text(point: dict) -> str:
    """The visible text of one selling point, without its inline HTML."""
    for material in point.get("materials") or []:
        if isinstance(material, dict) and material.get("type") == "TEXT":
            if material.get("materialCode") in (None, "atm_text"):
                text = html.unescape(re.sub(r"<[^>]*>", "", str(material.get("value"))))
                text = _text(unicodedata.normalize("NFKC", text))
                if text:
                    return text
    return ""


def _price(item: dict, points: list[dict], page_currency: str) -> tuple[str, str]:
    """(regular price, deal) of one card. A new-shopper or welcome-deal price never
    becomes the price: the regular price stays in Price and the deal goes in Deal."""
    prices = ae._module(item, "prices")
    log = ae._module(ae._module(item, "trace"), "utLogMap")
    sale = ae._module(prices, "salePrice")
    original = ae._module(prices, "originalPrice")
    labels = [_text(prices.get(k)) for k in ("builderType", "pricesStyle", "prefix")]
    labels += [_text(sale.get("priceType")), _text(original.get("priceType"))]
    labels += [_text(p.get(k)) for p in points for k in ("source", "sellingPointTagId")]
    labels += [_text(log.get(k)) for k in ("selling_point", "NewUserBenefit", "pro_tool_code")]
    labels += [_text(ae._module(item, "rainbow").get(k)) for k in ("rainbowType", "url")]
    welcome = any(_WELCOME.search(label) for label in labels)
    currency = _text(sale.get("currencyCode") or original.get("currencyCode")) or page_currency
    if not re.fullmatch(r"[A-Z]{3}", currency):
        return "", ""
    offer = _amount(sale.get("minPrice"))
    if offer is None:
        offer = _cents(log.get("salePriceAmount"))
    regular = _amount(original.get("minPrice"))
    if regular is None:
        regular = _cents(log.get("originPriceAmount"))
    if not welcome:
        # A guest sees the same seller discount as anyone; only welcome deals differ.
        shown = offer if offer is not None else regular
        return ae.money(shown, currency), ""
    deal = "Welcome deal"
    if offer is not None and (regular is None or offer < regular):
        deal += f" {ae.money(offer, currency)}"
    return ae.money(regular, currency), deal


def _store(item: dict) -> str:
    name = _text(ae._module(item, "store").get("storeName"))
    if name:
        return name
    # Organic cards carry no store; sponsored cards name it in their ad disclosure.
    extend = ae._module(ae._module(item, "trace"), "custom").get("p4pExtendParam")
    try:
        ad = json.loads(extend) if isinstance(extend, str) else None
    except ValueError, RecursionError:
        return ""
    return _text(ad.get("store_name")) if isinstance(ad, dict) else ""


def _shipping(item: dict, points: list[dict]) -> str:
    texts = [_text(ae._module(item, "logistics").get("shippingText"))]
    delivery = []
    for point in points:
        text = _point_text(point)
        if not text and point.get("source") == "Free_Shipping_atm":
            text = "Free shipping"
        if _SHIP.search(text):
            (delivery if text.lower().startswith("delivery") else texts).append(text)
    return "; ".join(dict.fromkeys(t for t in texts + delivery if t))


def _row(item: dict, page_currency: str = "") -> list[str] | None:
    pid = _text(item.get("productId"))
    title_data = ae._module(item, "title")
    title = _text(title_data.get("displayTitle")) or _text(title_data.get("seoTitle"))
    if not re.fullmatch(r"[0-9]{6,}", pid) or not title:
        return None
    points = item.get("sellingPoints")
    points = (
        [point for point in points if isinstance(point, dict)] if isinstance(points, list) else []
    )
    trade = ae._module(item, "trade")
    price, deal = _price(item, points, page_currency)
    return [
        pid,
        f"https://www.aliexpress.com/item/{pid}.html",
        title,
        price,
        deal,
        _text(trade.get("realTradeCount")) or _text(trade.get("tradeDesc")),
        _text(ae._module(item, "evaluation").get("starRating")),
        _store(item),
        _shipping(item, points),
    ]


def _page_currency(items: list) -> str:
    """The display currency every priced card on the page shares, or ""."""
    codes = {
        _text(ae._module(ae._module(item, "prices"), key).get("currencyCode"))
        for item in items
        if isinstance(item, dict)
        for key in ("salePrice", "originalPrice")
    } - {""}
    return codes.pop() if len(codes) == 1 else ""


class AliExpressSearchRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        return _target(url)

    async def run(self, ctx: RouteContext) -> RouteResult:
        cookies, state, why = await ae.load_session(ctx)
        after: Cookies = []

        async def keep_cookies(page: Any) -> None:
            if cookies:
                after.extend(await page.context.cookies())

        opts = BrowserOpts(
            timeout_s=ctx.timeout_s,
            wait=ctx.opts.wait,
            cookies=ae._with_region(cookies or []),
            capture=(ResponseMatch(ae.PUNISH, ""),),
            skip_resources=ae.SKIP_RESOURCES,
        )
        try:
            reply = await ctx.run_page(
                opts, keep_cookies, authenticated=bool(cookies), within_route_deadline=True
            )
        except Exception as exc:  # noqa: BLE001 - browser messages can include session data
            return RouteResult(
                "final",
                ctx.browser_id,
                reason=f"search page load failed ({type(exc).__name__})",
                no_cache=True,
            )
        if (
            reply.status == "blocked"
            or reply.cloudflare_challenge
            or reply.http_status in (403, 429, 503)
            or ae.page_blocked(reply.final_url, reply.html)
            or any(ae.PUNISH in response.url for response in reply.captured)
        ):
            return RouteResult(
                "final",
                ctx.browser_id,
                reason="AliExpress access challenge",
                block=True,
                no_cache=True,
            )
        if ae.login_destination(reply.final_url):
            if cookies:
                ctx.reject_session()
            return RouteResult(
                "final", ctx.browser_id, reason="login required", block=True, no_cache=True
            )
        parts = urlsplit(reply.final_url)
        if (
            reply.status != "ok"
            or parts.scheme != "https"
            or parts.netloc.lower() != "www.aliexpress.com"
            or not _PATH.fullmatch(unquote(parts.path))
        ):
            return RouteResult(
                "final", ctx.browser_id, reason="unexpected AliExpress search page", no_cache=True
            )
        if cookies and ctx.sessions:
            remaining = request_cookies(reply.final_url, ae._site_cookies(after))
            if not (ae._login_marker(remaining) and ctx.sessions.logged_in(ctx.session, remaining)):
                state = ae.EXPIRED
        logged_in = state == ae.LOGGED_IN
        items = await asyncio.to_thread(_products, reply.html)
        if items is None:
            return RouteResult(
                "final", ctx.browser_id, reason="the page sent no search data", no_cache=True
            )
        rows: dict[str, list[str]] = {}
        currency = _page_currency(items)
        for item in items:
            if isinstance(item, dict) and (row := _row(item, currency)):
                rows.setdefault(row[0], row)
        if items and not rows:
            return RouteResult(
                "final",
                ctx.browser_id,
                reason="unrecognized AliExpress product cards",
                no_cache=True,
            )
        marker = (
            "- **Prices:** your own, logged in with your AliExpress session."
            if logged_in
            else ae.session_line(state, why, search=True)
        )
        caption = f"AliExpress search results ({len(rows)})"
        table = Table(
            f"{caption}. {marker.removeprefix('- **Prices:** ')}", _COLUMNS, list(rows.values())
        )
        links = Links([LinkItem(row[2], row[1]) for row in rows.values()])
        return RouteResult(
            "ok",
            ctx.browser_id,
            title=caption,
            markdown=block_markdown(asdict(table)),
            blocks=[links, table],
            final_url=reply.final_url,
            no_cache=state in (ae.EXPIRED, ae.SESSION_ERROR),
            cache_variant="session" if logged_in else "",
        )
