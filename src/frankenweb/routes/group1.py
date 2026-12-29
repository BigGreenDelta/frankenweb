"""Read Group 1 stock data captured during the site's normal browser load."""

import json
import math
import re
from dataclasses import asdict
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..engines.base import BrowserOpts, Captured, Page, ResponseMatch
from ..envelope.render import block_markdown
from ..envelope.types import LinkItem, Links, Price, ProductFacts, Table
from ..extraction import entries, facts
from .base import Need, RouteContext, RouteResult

_HOST = "www.group1auto.co.uk"
_STOCK_ORIGIN = "https://prod.group1auto.co.uk"
_SEARCH_PATH = "/stock-search-service-api/stock/search"
_DETAIL_PATH = "/stock-service-api/stock/"
_USED_CARS = re.compile(r"/used-cars(?:/[^/]+)*/?")
_LISTING = re.compile(r"/used-cars/[^/]+-([0-9]+)/?")
_YEAR = re.compile(r"\b([12][0-9]{3})(?: \([0-9]{2}\))?$")
_CARDS = 'main search-results search-results-item a[href^="/used-cars/"]'
_COLUMNS = ["Title", "Price", "Mileage", "Year", "Link"]
_OVERVIEW = {
    "Body style": "bodyStyle",
    "Engine size": "engineSize",
    "Colour": "exteriorColour",
    "Fuel": "fuelType",
    "Gearbox": "transmission",
    "Doors": "doors",
}


def _target(url: str) -> str | None:
    parts = urlsplit(url)
    if (
        parts.scheme in {"https", "http"}
        and parts.netloc.lower() in {_HOST, "group1auto.co.uk"}
        and _USED_CARS.fullmatch(parts.path)
    ):
        return urlunsplit(("https", _HOST, parts.path.rstrip("/") + "/", parts.query, ""))
    return None


def _stock_id(path: str) -> str:
    match = _LISTING.fullmatch(path)
    return match[1] if match else ""


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split()).replace("\u2013", "-").replace("\u2014", "-")
    return str(value) if type(value) in {int, float} else ""


def _price(value: Any) -> Price | None:
    if type(value) in {int, float} and 0 < value < math.inf:
        return Price(float(value), "GBP")
    return None


def _price_text(price: Price | None) -> str:
    if price is None:
        return ""
    return f"£{price.amount:,.0f}" if price.amount.is_integer() else f"£{price.amount:,.2f}"


def _mileage(value: Any) -> str:
    return f"{value:,} miles" if type(value) is int and value >= 0 else ""


def _title(stock: dict[str, Any]) -> str:
    return " ".join(filter(None, (_text(stock.get("make")), _text(stock.get("model")))))


def _payload(captures: list[Captured], search: bool, ident: str) -> dict[str, Any]:
    for capture in reversed(captures):
        parts = urlsplit(capture.url)
        if capture.status != 200 or f"{parts.scheme}://{parts.netloc}" != _STOCK_ORIGIN:
            continue
        if search:
            if parts.path != _SEARCH_PATH:
                continue
        elif not parts.path.startswith(f"{_DETAIL_PATH}{ident}/"):
            continue
        try:
            stock = _object(json.loads(capture.body))
        except ValueError, RecursionError:
            continue
        if search and isinstance(stock.get("results"), list):
            return stock
        if not search and _text(stock.get("vehicleCodeId")) == ident:
            return stock
    return {}


def _search_result(
    stock: dict[str, Any], cards: dict[str, tuple[str, str]], engine: str, url: str
) -> RouteResult | None:
    results = stock.get("results")
    if not isinstance(results, list):
        return None
    rows: list[list[str]] = []
    for car in _items(results):
        link, label = cards.get(_text(car.get("vehicleCodeId")), ("", ""))
        name = _title(car)
        if not (name and link):
            continue
        title = " ".join(filter(None, (name, _text(car.get("specification")))))
        year = _YEAR.search(label)
        rows.append(
            [
                title,
                _price_text(_price(car.get("price"))),
                _mileage(car.get("odometerReading")),
                year[1] if year else "",
                link,
            ]
        )
    total = _object(stock.get("pager")).get("totalCount")
    if not rows and (results or type(total) is not int or total != 0):
        return None
    title = "Group 1 Auto used cars"
    summary = (
        f"{len(rows)} vehicles shown of {total:,} matches"
        if type(total) is int and total >= len(rows)
        else f"{len(rows)} vehicles shown"
    )
    complete = len(rows) == len(results) and all(all(row) for row in rows)
    table = Table("", _COLUMNS, rows)
    markdown = f"# {title}\n\n{summary}" + (f"\n\n{block_markdown(asdict(table))}" if rows else "")
    return RouteResult(
        "ok" if complete else "partial",
        engine,
        title=title,
        evidence=facts(
            entries=entries((row[0], row[-1]) for row in rows),
            total=total if type(total) is int and total >= len(rows) else None,
        ),
        markdown=markdown,
        blocks=[Links([LinkItem(row[0], row[-1]) for row in rows]), table] if rows else [],
        warnings=[] if complete else ["Some Group 1 cards or vehicle fields were missing"],
        final_url=url,
        no_cache=not complete,
    )


def _listing_result(stock: dict[str, Any], engine: str, url: str) -> RouteResult | None:
    name = _title(stock)
    if not name:
        return None
    title = " ".join(filter(None, (name, _text(stock.get("specification")))))
    price = _price(stock.get("price"))
    mileage = next(
        (
            value
            for group in _items(stock.get("locationGroup"))
            for item in _items(group.get("vehicleSpecificItems"))
            if (value := _mileage(item.get("odometerReading")))
        ),
        "",
    )
    reg_year = _text(stock.get("regDate")).partition("-")[0]
    attrs = {
        "Year": reg_year
        if re.fullmatch(r"[12][0-9]{3}", reg_year)
        else _text(stock.get("modelYear")),
        "Mileage": mileage,
        **{label: _text(stock.get(key)) for label, key in _OVERVIEW.items()},
    }
    attrs = {k: v for k, v in attrs.items() if v}
    specs: dict[str, dict[str, str]] = {}
    for group in _items(stock.get("technicalSpecification")):
        category = _text(group.get("category"))
        values = {
            label: value
            for item in _items(group.get("properties"))
            if (label := _text(item.get("description"))) and (value := _text(item.get("value")))
        }
        if category and values:
            specs.setdefault(category, {}).update(values)

    parts = [f"# {title}"]
    if price:
        parts.append(f"**Price** {_price_text(price)}")
    if attrs:
        parts.append("\n".join(f"- {label}: {value}" for label, value in attrs.items()))
    for category, values in specs.items():
        parts.extend((f"## {category}", "\n".join(f"- {k}: {v}" for k, v in values.items())))
    complete = bool(price and mileage and specs)
    product = ProductFacts(
        price=price,
        attributes=attrs or None,
        specifications=specs or None,
    )
    return RouteResult(
        "ok" if complete else "partial",
        engine,
        title=title,
        markdown="\n\n".join(parts),
        blocks=[product],
        evidence=facts(identity=title),
        warnings=[] if complete else ["Some Group 1 listing fields were missing"],
        final_url=url,
        no_cache=not complete,
    )


class Group1Route:
    name = "group1-used-cars"
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        return _target(url)

    async def run(self, ctx: RouteContext) -> RouteResult:
        ident = _stock_id(urlsplit(ctx.url).path)
        match = (
            ResponseMatch(f"{_STOCK_ORIGIN}{_DETAIL_PATH}{ident}/", label="vehicle")
            if ident
            else ResponseMatch(_SEARCH_PATH, origin=_STOCK_ORIGIN, label="stock search")
        )
        cards: dict[str, tuple[str, str]] = {}

        async def search_cards(page: Page) -> None:
            # CSS locators pierce open shadow roots. The JSON omits the
            # registration year and the canonical link shown on each card.
            links = await page.locator(_CARDS).evaluate_all(
                """nodes => nodes.map(node => [
                    node.getAttribute('href'),
                    node.querySelector('.vehicle-name')?.textContent || ''
                ])"""
            )
            for href, label in links:
                if isinstance(href, str) and (code := _stock_id(urlsplit(href).path)):
                    if link := _target(f"https://{_HOST}{href}"):
                        cards[code] = (link, _text(label))

        opts = BrowserOpts(
            timeout_s=ctx.timeout_s,
            wait=ctx.opts.wait,
            capture=(match,),
            capture_ms=6500,
            skip_resources=frozenset({"image", "font", "media"}),
        )
        reply = await ctx.run_page(
            opts, None if ident else search_cards, within_route_deadline=True
        )
        tried = frozenset({"browser", "stealth"})
        if reply.status == "blocked" or reply.cloudflare_challenge:
            return RouteResult(
                "final", ctx.browser_id, reason="Group 1 Auto blocked", block=True, no_cache=True
            )
        final = self.target(reply.final_url)
        if reply.status == "ok" and final and (urlsplit(final).path == urlsplit(ctx.url).path):
            stock = _payload(reply.captured, not ident, ident)
            result = (
                _listing_result(stock, ctx.browser_id, final)
                if ident
                else _search_result(stock, cards, ctx.browser_id, final)
            )
            if result is not None:
                return result
        return RouteResult(
            "failed",
            ctx.browser_id,
            tried=tried,
            reason="Group 1 stock data unavailable",
            no_cache=True,
        )
