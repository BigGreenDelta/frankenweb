"""CPC and Farnell UK via the element14 Product Search API."""

import asyncio
import json
import os
import re
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from ..envelope.types import Block, Table
from ..extraction import RouteFacts, entries, facts
from ..logs import REDACTOR
from ..secrets import OpError, SessionLocked, TokenHolder
from .base import Need, RouteContext, RouteResult

_KEY_RETRY_S = 300
_POSITIVE_NUMBER = re.compile(r"[1-9][0-9]{0,5}")
_NOISE = {"gclid", "cmp", "ost", "krypto", "ddkey", "gs"}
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
        return params, []
    search = re.fullmatch(r"(?:/w)?/search(?:/prl/results(?:/([0-9]+))?)?", path)
    warnings: list[str] = []
    if search and (words := query.get("st", [""])[0].strip()):
        params["term"] = "any:" + words
        if len(query["st"]) == 1:
            del query["st"]

        def number(names: tuple[str, ...], default: int) -> int:
            for name in names:
                if name in query and len(query[name]) == 1:
                    value = query[name][0]
                    if _POSITIVE_NUMBER.fullmatch(value):
                        del query[name]
                        return int(value)
            return default

        page = number(("page", "pageNumber", "pg"), 0)
        if path_page := search[1]:
            if _POSITIVE_NUMBER.fullmatch(path_page):
                if page and page != int(path_page):
                    warnings.append(f"Using path page {path_page} instead of query page {page}")
                page = int(path_page)
            else:
                warnings.append("Unsupported filter ignored: page")
        page = page or 1
        size = number(("pageSize", "page-size", "pagesize", "resultsPerPage", "ps"), 25)
        params["resultsSettings.offset"] = str((page - 1) * size)
        params["resultsSettings.numberOfResults"] = str(size)
    else:
        raise ValueError("element14 cannot list categories. Use a search URL like /search?st=fuse")
    return params, warnings + [
        f"Unsupported filter ignored: {name}"
        for name in query
        if name.lower() not in _NOISE and not name.lower().startswith("utm_")
    ]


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
    offset = int(params.get("resultsSettings.offset", "0"))
    if type(total) is not int or total < 0 or (offset < total and not items):
        raise ValueError("Invalid element14 response")
    title = f"{shop} results for {_text(term)}"
    lines = [f"Source: {shop} via element14. Delivery cost is unavailable.", ""]
    blocks: list[Block] = []
    evidence: RouteFacts = (
        facts(entries=() if not total else None, total=total) if kind != "id" else {}
    )
    if not items:
        lines.append(
            f"No results on this page. {total} results in total." if total else "No results."
        )
    else:
        if kind == "id":
            item = next(p for p in items if str(p["sku"]).casefold() == term.casefold())
            title = _text(item["displayName"])
            table = _details(item, lines)
            prices = _items(item.get("prices"))
            cost = prices[0].get("cost") if prices else None
            # The first break is the price of the smallest order, in pounds before VAT.
            cost = str(cost) if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(cost)) else None
            evidence = facts(
                identity=str(item["displayName"]),
                variant=str(item["sku"]),
                price=cost,
                currency="GBP" if cost else None,
            )
        else:
            lines.append(f"Showing {offset + 1} to {offset + len(items)} of {total} results.")
            rows = []
            found = []
            for item in items:
                url = (
                    _link(item.get("productURL"))
                    or f"https://{host}/dp/{quote(str(item['sku']), safe='')}"
                )
                found.append((str(item["displayName"]), url))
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
            evidence = facts(entries=entries(found), total=total)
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
        evidence=evidence,
    )


class Element14Route:
    name = "element14"
    needs: frozenset[Need] = frozenset({"fetcher"})

    def __init__(self, tokens: TokenHolder | None = None) -> None:
        self._tokens = tokens
        self._ref = os.environ.get("FW_ELEMENT14_REF", "").strip()
        self._pending: asyncio.Task[tuple[str, float]] | None = None
        if tokens:
            tokens.on_change(self._reset)

    def _reset(self) -> None:
        self._pending = None

    def target(self, url: str) -> str | None:
        return url if urlsplit(url).hostname in SHOPS else None

    def _read(self, tokens: TokenHolder) -> tuple[str, float]:
        try:
            key = tokens.read(self._ref).decode("ascii").strip()
        except OpError, SessionLocked, UnicodeError, OSError:
            key = ""
        return key, float("inf") if key else monotonic() + _KEY_RETRY_S

    async def run(self, ctx: RouteContext) -> RouteResult:
        def error(reason: str) -> RouteResult:
            return RouteResult("final", ctx.fetcher_id, reason=reason, no_cache=True)

        try:
            params, warnings = request_params(ctx.url)
        except ValueError as exc:
            return error(str(exc))

        if not self._ref:
            return error(
                "Missing element14 API key. Configure FW_ELEMENT14_REF and load the secret pipe."
            )
        unreadable = "Could not read the element14 API key"
        if not self._tokens or not self._tokens.loaded:
            return error(unreadable)
        task = self._pending
        if task is None or task.cancelled() or (task.done() and monotonic() >= task.result()[1]):
            task = self._pending = asyncio.create_task(asyncio.to_thread(self._read, self._tokens))
        key, _ = await asyncio.shield(task)
        if not key or task is not self._pending:
            return error(unreadable)

        # The URL, redirect target, exception and even a JSON error may echo the key.
        with REDACTOR.protect([{"name": "callInfo.apiKey", "value": key}]) as clean:
            query = urlencode({**params, "callInfo.apiKey": key})
            try:
                reply = await ctx.get(f"{ENDPOINT}?{query}", raw=True, follow_redirects=False)
            except Exception:  # noqa: BLE001 - never expose the request URL
                return error("element14 service is unavailable")
            raw = reply.raw or b""
            try:
                data = json.loads(raw)
            except ValueError, RecursionError:
                data = None
            match data:
                case {"Fault": {"Detail": {"searchException": {"exceptionCode": code}}}} if str(
                    code
                ) in {"200001", "200004"}:
                    return error("element14 has no such product")
            status = reply.http_status
            if status == 429 or (status == 403 and re.search(rb"over (qps|rate)", raw, re.I)):
                return error("element14 request limit reached")
            if status in (401, 403):
                return error("element14 refused the API key")
            if not status or 500 <= status < 600:
                return error("element14 service is unavailable")
            if reply.status != "ok" or status != 200:
                return error(f"element14 request failed (HTTP {status})")
            if not isinstance(data, dict):
                return error("Invalid element14 API response")
            try:
                if "Fault" in data or data.get("error") or data.get("errors"):
                    return error("element14 API returned an error")
                wrapper = (
                    "premierFarnellPartNumberReturn"
                    if params["term"].startswith("id:")
                    else "keywordSearchReturn"
                )
                result = data.get(wrapper)
                if not isinstance(result, dict):
                    return error("Invalid element14 API response")
                if result.get("error") or result.get("errors"):
                    return error("element14 API returned an error")
                # Check decoded values too, including JSON Unicode escapes.
                body = json.dumps(result, ensure_ascii=False)
                if key in body or clean(body) != body:
                    return error("element14 API reflected credentials")
                page = render(params, result, warnings)
            except ValueError, StopIteration, RecursionError:
                return error("Invalid element14 API response")
        page.engine_id = ctx.fetcher_id
        return page
