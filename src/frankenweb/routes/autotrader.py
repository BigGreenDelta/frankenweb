"""Autotrader UK car adverts and their spec panel from the page's loader data."""

import asyncio
import json
import re
from typing import Any
from urllib.parse import urlsplit

from ..engines.base import BrowserOpts
from ..envelope.types import Block, ImageItem, Images, ProductFacts
from ..extraction import facts
from .base import Need, RouteContext, RouteResult
from .product_facts import parse_html, parse_price

_HOST = "www.autotrader.co.uk"
_PATH = re.compile(r"/car-details/\d+/?", re.ASCII)
_STATE = "window.__staticRouterHydrationData = JSON.parse("
_MEDIA = "https://m.atcdn.co.uk/a/media/"


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip().replace("\u2013", "-").replace("\u2014", "-")
    return str(value) if type(value) in (int, float) else ""


def _pairs(value: Any, label: str = "label", field: str = "value") -> dict[str, str]:
    return {
        key: text
        for item in _items(value)
        if (key := _text(item.get(label))) and (text := _text(item.get(field)))
    }


def _state(html: str) -> dict[str, Any]:
    tree = parse_html(html)
    if tree is None:
        return {}
    decoder = json.JSONDecoder()
    for script in tree.xpath("//script[not(@src)]/text()"):
        source = script.strip()
        if not source.startswith(_STATE):
            continue
        try:
            encoded, _ = decoder.raw_decode(source[len(_STATE) :])
            data = _object(json.loads(encoded))
        except TypeError, ValueError:
            continue
        return _object(_object(data.get("loaderData")).get("car-details"))
    return {}


def _bullets(values: dict[str, str]) -> str:
    return "\n".join(f"- {key}: {value}" for key, value in values.items())


def _section(parts: list[str], heading: str, body: str) -> None:
    if body:
        parts.extend((heading, body))


def _photos(advert: dict[str, Any]) -> Images:
    gallery = _object(advert.get("gallery"))
    urls = dict.fromkeys(
        _text(image.get("url")).replace("/{resize}/", "/w600/")
        for image in _items(gallery.get("images"))
    )
    return Images([ImageItem(url, "Vehicle photo") for url in urls if url.startswith(_MEDIA)])


def _history(advert: dict[str, Any]) -> str:
    summary = _object(_object(advert.get("history")).get("vehicleCheck"))
    headline = " - ".join(
        text for key in ("title", "statusText") if (text := _text(summary.get(key)))
    )
    checks = _pairs(summary.get("detailChecks"), field="status") or _pairs(
        summary.get("basicChecks"), field="status"
    )
    finance = _text(_object(summary.get("tradeFinance")).get("outstandingFinanceStatus"))
    if finance:
        checks["Outstanding trade finance"] = finance
    return "\n\n".join(part for part in (headline, _bullets(checks)) if part)


def _features(vehicle: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    for group in _items(_object(vehicle.get("features")).get("categories")):
        category = _text(group.get("category"))
        items = [
            f"- {name}" + (" (optional)" if item.get("type") == "Optional" else "")
            for item in _items(group.get("items"))
            if (name := _text(item.get("name")))
        ]
        if category and items:
            parts.extend((f"#### {category}", "\n".join(items)))
    return parts


def _seller(state: dict[str, Any]) -> dict[str, str]:
    seller = _object(state.get("advertiserData"))
    branding = _object(seller.get("branding")).get("type")
    kind = {"TRADE": "Dealer", "PRIVATE": "Private seller"}.get(_text(branding), "")
    town = _text(_object(seller.get("location")).get("town"))
    name = _text(seller.get("name"))
    rating = _object(_object(seller.get("reviews")).get("rating")).get("value")
    details = {"Name": name, "Type": kind, "Location": town}
    if isinstance(rating, int | float) and not isinstance(rating, bool) and 0 < rating <= 5:
        details["Seller rating"] = f"{rating}/5"
    return {key: value for key, value in details.items() if value}


def _result(state: dict[str, Any], engine: str, url: str) -> RouteResult | None:
    advert = _object(state.get("advert"))
    details = _object(advert.get("details"))
    title = _text(details.get("title"))
    if not title:
        return None
    listing = _object(state.get("advertData"))
    vehicle = _object(state.get("vehicleData"))
    pricing = _object(state.get("pricingData"))
    tracking = _object(state.get("trackingAdvert"))
    overview = _pairs(vehicle.get("keySpecification"))
    specifications = {
        name: values
        for group in _items(vehicle.get("specifications"))
        if (name := _text(group.get("category"))) and (values := _pairs(group.get("items"), "name"))
    }
    equipment = _features(vehicle)
    cash = _object(pricing.get("cashPrice"))
    price_text = _text(cash.get("formattedAmount"))
    price = parse_price(price_text) or parse_price(_text(cash.get("amount")), "GBP")
    market = _object(pricing.get("marketPriceRating"))

    parts = [f"# {title}"]
    if subtitle := _text(details.get("subTitle")):
        parts.append(subtitle)
    if price:
        parts.append(f"**Price** {price_text or f'£{price.amount:,.2f}'}")
    _section(parts, "## Overview", _bullets(overview))
    description = listing.get("description")
    if isinstance(description, list):
        _section(parts, "## Description", "\n\n".join(filter(None, map(_text, description))))
    if specifications or equipment:
        parts.append("## Car features and spec")
    for category, values in specifications.items():
        _section(parts, f"### {category}", _bullets(values))
    if equipment:
        parts.extend(("### Equipment and features", *equipment))
    _section(parts, "## Running costs", _bullets(_pairs(vehicle.get("runningCosts"))))
    _section(parts, "## Vehicle check", _history(advert))
    seller = _seller(state)
    _section(parts, "## Seller", _bullets(seller))
    _section(
        parts,
        "## Price rating",
        " - ".join(
            value for key in ("label", "comparisonDescription") if (value := _text(market.get(key)))
        ),
    )

    attributes = {
        **{key.capitalize(): _text(tracking.get(key)) for key in ("make", "model", "year")},
        **overview,
    }
    blocks: list[Block] = [
        ProductFacts(
            price=price,
            seller=seller.get("Name", ""),
            attributes={key: value for key, value in attributes.items() if value} or None,
            specifications=specifications or None,
        )
    ]
    if (photos := _photos(advert)).items:
        blocks.append(photos)
        _section(
            parts,
            f"## Photos ({len(photos.items)})",
            " ".join(f"[{i}]({photo.src})" for i, photo in enumerate(photos.items, start=1)),
        )
    complete = bool(specifications and equipment)
    return RouteResult(
        "ok" if complete else "partial",
        engine,
        title=title,
        markdown="\n\n".join(parts),
        blocks=blocks,
        warnings=[] if complete else ["Autotrader did not include the full spec and equipment"],
        final_url=url,
        no_cache=not complete,
        evidence=facts(identity=title),
    )


class AutotraderRoute:
    name = "autotrader-car-details"
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        parts = urlsplit(url)
        if (
            parts.scheme in ("http", "https")
            and parts.netloc.lower() in (_HOST, "autotrader.co.uk")
            and _PATH.fullmatch(parts.path)
        ):
            return f"https://{_HOST}{parts.path.rstrip('/')}"
        return None

    async def run(self, ctx: RouteContext) -> RouteResult:
        opts = BrowserOpts(
            timeout_s=ctx.timeout_s,
            wait=ctx.opts.wait,
            skip_resources=frozenset({"image", "font", "media"}),
        )
        reply = await ctx.run_page(opts, within_route_deadline=True)
        tried = frozenset({"stealth"})
        if reply.status == "blocked" or reply.cloudflare_challenge:
            return RouteResult("blocked", ctx.browser_id, tried=tried, reason="Autotrader blocked")
        if reply.status == "ok" and self.target(reply.final_url) == ctx.url:
            source = ctx.mask(reply.html) if ctx.mask else reply.html
            result = await asyncio.to_thread(_read, source, ctx.browser_id, ctx.url)
            if result is not None:
                return result
        return RouteResult(
            "failed",
            ctx.browser_id,
            tried=tried,
            reason="Autotrader advert data unavailable",
            no_cache=True,
        )


def _read(html: str, engine: str, url: str) -> RouteResult | None:
    return _result(_state(html), engine, url)
