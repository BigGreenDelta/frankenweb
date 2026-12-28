"""CPC and Farnell UK via the element14 Product Search API."""

import re
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from ..envelope.types import Block, Table
from .base import RouteResult

SHOPS = {"cpc.farnell.com": "CPC", "uk.farnell.com": "Farnell UK"}
ENDPOINT = "https://api.element14.com/catalog/products"


def request_params(url: str) -> tuple[dict[str, str], list[str]]:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host not in SHOPS:
        raise ValueError("Unsupported element14 store")
    params = {
        "storeInfo.id": host,
        "versionNumber": "1.4",
        "callInfo.responseDataFormat": "json",
        "resultsSettings.responseGroup": "large",
    }
    query = parse_qs(parts.query, keep_blank_values=True)
    path = unquote(parts.path.rstrip("/"))
    if match := re.search(r"/dp/([A-Za-z0-9._-]+)$", path):
        params["term"] = "id:" + match[1]
    elif path in {"/search", "/w/search"} and (words := query.get("st", [""])[0].strip()):
        params["term"] = "any:" + words
        if len(query["st"]) == 1:
            del query["st"]

        def number(names: tuple[str, ...], default: int) -> int:
            for name in names:
                if name in query and len(query[name]) == 1:
                    value = query[name][0]
                    if re.fullmatch(r"[1-9][0-9]{0,5}", value):
                        del query[name]
                        return int(value)
            return default

        page = number(("page", "pageNumber", "pg"), 1)
        size = number(("pageSize", "page-size", "pagesize", "resultsPerPage", "ps"), 25)
        params["resultsSettings.offset"] = str((page - 1) * size)
        params["resultsSettings.numberOfResults"] = str(size)
    else:
        raise ValueError("element14 cannot list categories. Use a search URL like /search?st=fuse")
    return params, [f"Unsupported filter ignored: {name}" for name in query]


type Product = dict[str, Any]


def _items(value: object) -> list[Product]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value: object) -> str:
    if not isinstance(value, (str, int, float)):
        return ""
    return re.sub(r"([\\`*_[\]<>|])", r"\\\1", " ".join(str(value).split()))


def _link(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(r"https?://[^\s<>|]+", value):
        return value
    return ""


def _price(row: Product) -> str:
    prices = []
    if cost := _text(row.get("cost")):
        prices.append(f"£{cost}")
    if taxed := _text(row.get("costIncTax")):
        prices.append(f"£{taxed} incl. VAT")
    return " / ".join(prices) or "Unknown"


def _stock(item: Product) -> str:
    stock = item.get("stock")
    level = stock.get("level") if isinstance(stock, dict) else None
    return _text(item.get("inv") if level is None else level) or "Unknown"


def _details(item: Product, lines: list[str]) -> Table:
    stock = item.get("stock")
    lead = _text(stock.get("leastLeadTime")) if isinstance(stock, dict) else ""
    lines.extend(
        [
            f"- Order code: {_text(item['sku'])}",
            f"- Manufacturer part number: {_text(item.get('translatedManufacturerPartNumber'))}",
            f"- Stock: {_stock(item)}",
            f"- Lead time: {lead or 'Unknown'}",
            f"- Pack size: {_text(item.get('packSize')) or 'Unknown'}",
            f"- Minimum order: {_text(item.get('translatedMinimumOrderQuality')) or 'Unknown'}",
            f"- Order multiple: {_text(item.get('orderMultiples')) or 'Unknown'}",
        ]
    )
    for sheet in _items(item.get("datasheets")):
        if link := _link(sheet.get("url")):
            lines.append(f"- [Datasheet](<{link}>)")
    image = item.get("image")
    if isinstance(image, dict) and (link := _link(image.get("mainImageURL"))):
        lines.extend(["", f"![Product image](<{link}>)"])
    if attributes := _items(item.get("attributes")):
        lines.extend(["", "## Attributes", ""])
        for attr in attributes:
            value = _text(attr.get("attributeValue"))
            unit = _text(attr.get("attributeUnit"))
            lines.append(f"- {_text(attr.get('attributeLabel'))}: {value} {unit}".rstrip())
    rows = [
        [_text(p.get("from")), _text(p.get("to")), _price(p)] for p in _items(item.get("prices"))
    ]
    return Table("Price breaks", ["From", "To", "Price"], rows)


def render(params: dict[str, str], result: Product, warnings: list[str]) -> RouteResult:
    host = params["storeInfo.id"]
    shop = SHOPS[host]
    kind, _, term = params["term"].partition(":")
    total = result.get("numberOfResults")
    items = [p for p in _items(result.get("products")) if p.get("sku") and p.get("displayName")]
    if type(total) is not int or total < 0 or (total and not items):
        raise ValueError("Invalid element14 response")
    title = f"{shop} results for {_text(term)}"
    lines = [f"Source: {shop} via element14. Delivery cost is unavailable.", ""]
    blocks: list[Block] = []
    if not items:
        lines.append("No results.")
    else:
        if kind == "id":
            item = next(p for p in items if str(p["sku"]).casefold() == term.casefold())
            title = _text(item["displayName"])
            table = _details(item, lines)
        else:
            offset = int(params["resultsSettings.offset"])
            lines.append(f"Showing {offset + 1} to {offset + len(items)} of {total} results.")
            rows = []
            for item in items:
                url = (
                    _link(item.get("productURL"))
                    or f"https://{host}/dp/{quote(str(item['sku']), safe='')}"
                )
                prices = _items(item.get("prices"))
                rows.append(
                    [
                        _text(item["displayName"]),
                        _text(item.get("translatedManufacturerPartNumber")),
                        _text(item["sku"]),
                        _price(prices[0]) if prices else "Unknown",
                        _stock(item),
                        f"[View](<{url}>)",
                    ]
                )
            table = Table(
                "Results",
                ["Title", "Manufacturer part number", "Order code", "Price", "Stock", "Link"],
                rows,
            )
        if table.rows:
            blocks.append(table)
            lines.extend(["", f"## {table.caption}", "", "| " + " | ".join(table.columns) + " |"])
            lines.append("| " + " | ".join("---" for _ in table.columns) + " |")
            lines.extend("| " + " | ".join(row) + " |" for row in table.rows)
        else:
            lines.append("Price unavailable.")
    return RouteResult(
        "partial" if warnings else "ok",
        title=title,
        markdown="\n".join([f"# {title}", "", *lines]),
        blocks=blocks,
        warnings=warnings,
        no_cache=True,
    )
