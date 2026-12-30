"""Read a PriceSpy UK product page: every shop's offer, from the state the page carries.

The HTML shows a few offers and folds the rest away. The full list is JSON inside the
React stream the page pushes to self.__next_f, as offerRows. A value the stream has
written before is a reference to it: "$90:props:children:0:props:offerRows:0:shop".
"""

import asyncio
import json
import re
from dataclasses import asdict, dataclass, replace
from urllib.parse import parse_qs, urlsplit

from lxml import etree

from ..envelope.render import block_markdown
from ..envelope.types import Block, Price, ProductFacts, Table
from ..extraction import facts
from ..judge import looks_blocked
from . import product_facts
from .base import Need, RouteContext, RouteResult

NAME = "pricespy"
_HOSTS = {"pricespy.co.uk", "www.pricespy.co.uk"}
_SLUG = re.compile(r"--p(\d+)/?$")
_PUSH = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_ROWS = '"offerRows":'
_COLUMNS = ["Shop", "Price", "Was", "Delivery", "Condition", "Stock", "Offer", "Link"]


@dataclass(frozen=True)
class _Offer:
    price: Price
    condition: str
    row: list[str]


def _target(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.netloc.lower() not in _HOSTS:
        return None
    if parts.path == "/product.php":
        number = parse_qs(parts.query).get("p", [""])[0]
    else:
        slug = _SLUG.search(parts.path)
        number = slug[1] if slug else ""
    if not (number.isascii() and number.isdecimal()):
        return None
    return f"https://pricespy.co.uk/product.php?p={number}"


def _resolved(value: object, rows: list[object]) -> object:
    """value, or what its reference into the offer list names; None for any other."""
    for _ in range(4):  # a reference can name a reference
        if not isinstance(value, str) or not value.startswith("$"):
            return value
        if value.startswith("$$"):  # a text that starts with a dollar sign
            return value[1:]
        _, found, path = value.partition(":offerRows:")
        if not found:
            return None
        value = rows
        for key in path.split(":"):
            if isinstance(value, list) and key.isdecimal() and int(key) < len(value):
                value = value[int(key)]
            elif isinstance(value, dict):
                value = value.get(key)
            else:
                return None
    return None


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _price(value: object) -> Price | None:
    if not isinstance(value, dict):
        return None
    amount, currency = value.get("amount"), _text(value.get("currency"))
    if not isinstance(amount, int | float) or isinstance(amount, bool) or not currency:
        return None
    return Price(float(amount), currency)


def _money(price: Price | None) -> str:
    if price is None:
        return ""
    return (
        f"£{price.amount:,.2f}"
        if price.currency == "GBP"
        else f"{price.amount:,.2f} {price.currency}"
    )


def _best(offers: list[_Offer]) -> ProductFacts | None:
    """The lowest price of a new item, or of any item when no shop sells it new."""
    if not offers:
        return None
    new = [offer for offer in offers if offer.condition == "New"]
    best = min(new or offers, key=lambda offer: offer.price.amount)
    note = "lowest price of a new item" if new else "lowest price, no shop lists a new item"
    return ProductFacts(
        replace(best.price, condition=best.condition or None),
        availability=best.row[_COLUMNS.index("Stock")],
        seller=best.row[0],
        prices=note,
    )


def _offers(source: str) -> list[_Offer] | None:
    """One row per offer, or None when the page state is absent or has another shape."""
    try:
        state = "".join(json.loads(text) for text in _PUSH.findall(source))
        at = state.find(_ROWS)
        if at < 0:
            return None
        found, _ = json.JSONDecoder().raw_decode(state, at + len(_ROWS))
    except ValueError, RecursionError:
        return None
    if not isinstance(found, list):
        return None
    table = []
    for offer in found:
        if not isinstance(offer, dict):
            return None

        def read(value: object, *keys: str | int) -> object:
            value = _resolved(value, found)
            for key in keys:
                if isinstance(value, dict):
                    value = value.get(key)
                elif isinstance(value, list) and isinstance(key, int) and key < len(value):
                    value = value[key]
                else:
                    return None
                value = _resolved(value, found)
            return value

        shop, price = _text(read(offer, "shop", "name")), _price(read(offer, "price"))
        if not shop or price is None:
            return None
        was = _price(read(offer, "originalPrice"))
        shown = _money(price)
        condition, grade = (_text(read(offer, key)) for key in ("condition", "conditionGrade"))
        table.append(
            _Offer(
                price,
                condition,
                [
                    shop,
                    f"{shown} (members)" if read(offer, "isPaidMembership") is True else shown,
                    "" if was == price else _money(was),
                    _money(_price(read(offer, "shipping", "nodes", 0, "price"))),
                    f"{condition}, {grade}" if grade not in ("", "Unknown") else condition,
                    product_facts.stock_label(read(offer, "stockStatus")),
                    _text(read(offer, "name")),
                    _text(read(offer, "clickoutUrl")),
                ],
            )
        )
    return table


def _page(source: str) -> tuple[str, str]:
    """The product's name, and the page without its cut-down offer list."""
    tree = product_facts.parse_html(source)
    if tree is None:
        return "", ""
    name = product_facts._first_text(tree, ["//h1/span", "//h1"])
    for heading in tree.xpath('//h2[normalize-space(.)="Compare prices and shops"]'):
        heading.getparent().drop_tree()
    return name, etree.tostring(tree, encoding="unicode", method="html")


class PriceSpyRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        return _target(url)

    async def run(self, ctx: RouteContext) -> RouteResult:
        reply = await ctx.get(ctx.url, page=True)
        engine = ctx.fetcher_id
        if reply.status == "blocked" or reply.cloudflare_challenge or looks_blocked("", reply.html):
            return RouteResult(
                "final", engine, block=True, reason="PriceSpy access blocked", no_cache=True
            )
        if reply.status != "ok" or _target(reply.final_url) != ctx.url:
            return RouteResult("failed", engine, reason="PriceSpy product page unavailable")
        source = ctx.mask(reply.html) if ctx.mask else reply.html
        offers = await asyncio.to_thread(_offers, source)
        if offers is None:
            # The chain still gives the lowest price, and marks the page as partial.
            return RouteResult("failed", engine, reason="PriceSpy offers could not be read")
        name, rest = await asyncio.to_thread(_page, source)
        blocks: list[Block] = []
        lines = [f"# {name}"] if name else []
        if best := _best(offers):
            table = Table(f"Shop offers ({len(offers)})", _COLUMNS, [offer.row for offer in offers])
            blocks = [best, table]
            lines.append(block_markdown(asdict(table)))
        else:
            lines.append("PriceSpy lists no offers for this product.")
        if ctx.convert and rest:
            lines.append((await ctx.convert(rest, reply.final_url)).markdown)
        return RouteResult(
            "ok",
            engine,
            title=name,
            markdown="\n\n".join(lines),
            blocks=blocks,
            final_url=reply.final_url,
            evidence=facts(identity=name or None),
        )
