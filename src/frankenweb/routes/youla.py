"""Read the public listing in Youla's initial state while the app is loading."""

import json
import re
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any
from urllib.parse import urlsplit

from lxml import etree
from lxml.html import fromstring

from ..envelope.tokens import utf8

_STATE = re.compile(r"\s*window\.__YOULA_STATE__\s*=\s*")


def _listing(html: str, path: str) -> dict[str, Any] | None:
    for script in fromstring(html).iter("script"):
        source = script.text or ""
        if not (start := _STATE.match(source)):
            continue
        state, _ = json.JSONDecoder().raw_decode(source, start.end())
        route = state["data"]
        key = route["routeParams"]["productId"]
        if route["currentRouteName"] != "product" or not key or not path.endswith(f"-{key}"):
            return None
        for item in state["entities"]["products"]:
            if item["id"] == key and item["url"] == path and item["isPublished"] is True:
                return item
    return None


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = escape(" ".join(utf8(value).split()), quote=False)
    return re.sub(r"([\\`*_\[\]])", r"\\\1", text)


def _date(value: object) -> str:
    if isinstance(value, dict):
        stamp, offset = value.get("timestamp"), value.get("offset")
        if type(stamp) is int and type(offset) is int:
            try:
                zone = timezone(timedelta(seconds=offset))
                return datetime.fromtimestamp(stamp, zone).date().isoformat()
            except ValueError, OSError, OverflowError:
                pass
    return ""


def listing_details(html: str, url: str, markdown: str) -> str:
    """Only the item named by both the current route and the final page URL."""
    if "__YOULA_STATE__" not in html:
        return ""
    try:
        parts = urlsplit(url)
        if parts.hostname not in {"youla.ru", "www.youla.ru"}:
            return ""
        item = _listing(html, parts.path.rstrip("/"))
        if item is None:
            return ""
        price = item.get("price")
        condition = next(
            (
                _text(attr.get("rawValue"))
                for attr in item.get("attributes", [])
                if attr.get("slug") == "sostojanie_general"
            ),
            "",
        )
        fields = (
            ("Listing", _text(item.get("name"))),
            ("Price", f"{price // 100}.{price % 100:02d} RUB" if type(price) is int else ""),
            ("Condition", condition),
            ("Seller", _text(item.get("owner", {}).get("name"))),
            ("Location", _text(item.get("location", {}).get("description"))),
            ("Published", _date(item.get("datePublished"))),
            ("Description", _text(item.get("description"))),
        )
    except etree.ParserError, ValueError, TypeError, KeyError, AttributeError, RecursionError:
        return ""
    return "\n".join(f"- {k}: {v}" for k, v in fields if v and v not in markdown)
