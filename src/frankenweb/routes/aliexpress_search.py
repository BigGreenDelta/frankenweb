"""Read product cards from the AliExpress search page's embedded Dida state."""

import asyncio
import json
import math
import re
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
_WELCOME = re.compile(r"welcome.?deal|new.?shopper|new.?user|first.?order", re.I)
_COLUMNS = ["Item ID", "Link", "Title", "Price", "Sold", "Rating", "Store", "Shipping"]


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


def _price(prices: dict, points: list, logged_in: bool) -> str:
    sale = ae._module(prices, "salePrice")
    labels = [_text(prices.get(k)) for k in ("builderType", "pricesStyle", "prefix")]
    labels.append(_text(sale.get("priceType")))
    labels.extend(_text(p.get(k)) for p in points for k in ("source", "sellingPointTagId"))
    welcome = any(_WELCOME.search(label) for label in labels)
    original = ae._module(prices, "originalPrice")
    for price in (sale, original) if logged_in and not welcome else (original,):
        value = price.get("minPrice")
        currency = _text(price.get("currencyCode") or sale.get("currencyCode"))
        if (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and 0 <= value < math.inf
            and re.fullmatch(r"[A-Z]{3}", currency)
        ):
            return ae.money(value, currency)
    return ""


def _row(item: dict, logged_in: bool) -> list[str] | None:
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
    store = ae._module(item, "store")
    shipping = _text(ae._module(item, "logistics").get("shippingText"))
    if any(point.get("source") == "Free_Shipping_atm" for point in points):
        shipping = "Free shipping"
    return [
        pid,
        f"https://www.aliexpress.com/item/{pid}.html",
        title,
        _price(ae._module(item, "prices"), points, logged_in),
        _text(trade.get("realTradeCount")) or _text(trade.get("tradeDesc")),
        _text(ae._module(item, "evaluation").get("starRating")),
        _text(store.get("storeName")),
        shipping,
    ]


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
            or unquote(parts.path).casefold() != unquote(urlsplit(ctx.url).path).casefold()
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
        for item in items:
            if isinstance(item, dict) and (row := _row(item, logged_in)):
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
            else ae.session_line(state, why)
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
