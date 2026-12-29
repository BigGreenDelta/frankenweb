"""Read Hetzner's dedicated catalog and cloud product tables."""

import asyncio
import json
import re
from dataclasses import asdict, replace
from urllib.parse import urlsplit, urlunsplit

from lxml import html
from lxml.html import HtmlElement

from ..engines.base import BrowserOpts, Captured, Page, PageWait, ResponseMatch
from ..envelope.render import block_markdown
from ..envelope.types import Table
from ..extraction import entries, facts
from ..judge import looks_blocked
from .base import Need, RouteContext, RouteResult

_HOST = "www.hetzner.com"
_ORIGIN = f"https://{_HOST}"
_PATHS = {"/cloud/", "/dedicated-rootserver/"}
_FAMILIES = {
    "/cloud/cost-optimized/": "Cost-Optimized",
    "/cloud/regular-performance/": "Regular Performance",
    "/cloud/general-purpose/": "General Purpose",
}
_CATALOG_PATH = "/_resources/app/data/app/live_data_en_"
_SELECTOR_TIMEOUT_MS = 5000
_CATALOGS = {
    ResponseMatch(f"{_CATALOG_PATH}{currency}.json", origin=_ORIGIN): symbol
    for currency, symbol in (("EUR", "€"), ("USD", "$"))
}
_MONEY = re.compile(r"(?:[€$]\s*\d[\d.,]*|\d[\d.,]*\s*[€$])")
_ZERO_MONEY = re.compile(r"(?:[€$]\s*0+(?:[.,]0+)?|0+(?:[.,]0+)?\s*[€$])")
_DEDICATED_CARDS = r"""() => {
    return Array.from(document.querySelectorAll('.product-list-element')).flatMap(card => {
        const name = card.querySelector('.product-name-sf')?.textContent.trim() ?? '';
        if (!/^(?:AX|EX|GEX|SX|DX)\d+(?:-[A-Z])?$/.test(name)) return [];
        const monthly = card.querySelector('.product-price-sf ho-price-container.price');
        const price = monthly?.shadowRoot?.querySelector('.main_price')?.textContent
            || monthly?.querySelector('.visually-hidden')?.textContent || '';
        return [[name, price]];
    });
}"""


def _price(text: str) -> str:
    amount = _MONEY.search(text)
    return text if amount and not _ZERO_MONEY.fullmatch(amount[0]) else ""


def _text(node: HtmlElement, selector: str) -> str:
    elements = node.cssselect(selector)
    return " ".join(" ".join(elements[0].itertext()).split()) if elements else ""


def _catalog_price(amount: object, symbol: str, *, minimum: float) -> str:
    if (
        isinstance(amount, (int, float))
        and not isinstance(amount, bool)
        and minimum <= amount <= 1e9
    ):
        return f"{symbol} {amount:,.2f}"
    return ""


def _catalog(captures: list[Captured]) -> dict[str, tuple[str, str]]:
    for capture in captures:
        if capture.status != 200:
            continue
        symbol = next((s for match, s in _CATALOGS.items() if match.matches_url(capture.url)), "")
        if not symbol:
            continue
        try:
            data = json.loads(capture.body)
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(servers := data.get("server"), list):
            continue
        rows: dict[str, tuple[str, str]] = {}
        for server in servers:
            if not isinstance(server, dict) or not isinstance(name := server.get("name"), str):
                continue
            if not re.fullmatch(r"(?:AX|EX|GEX|SX|DX)\d+(?:-[A-Z])?", name):
                continue
            prices = server.get("priceData")
            if isinstance(prices, dict):
                rows[name] = (
                    _catalog_price(prices.get("price"), symbol, minimum=0.01),
                    _catalog_price(prices.get("setupPrice"), symbol, minimum=0),
                )
            else:
                rows[name] = ("", "")
        if rows:
            return rows
    return {}


def _cloud_types(source: str, family: str) -> list[list[str]]:
    if not source.strip():
        return []
    rows: list[list[str]] = []
    for card in html.fromstring(source).cssselect("main .cloud-matrix-product"):
        name = _text(card, ".name-cell")
        if not name:
            continue
        price = _price(_text(card, ".month-price-cell ho-price-container .visually-hidden"))
        quotas = {}
        for location in card.cssselect(".location-box"):
            if price and _text(location, ".detail-price .visually-hidden") == price:
                traffic = _text(location, ".traffic-info-amount")
                widget = location.cssselect(".detail-price ho-price-container[location]")
                if traffic and widget and (code := widget[0].get("location")):
                    quotas[code] = traffic
        traffic = ", ".join(f"{quota} ({location})" for location, quota in quotas.items())
        rows.append(
            [
                name,
                family,
                _text(card, ".cpu-cell"),
                _text(card, ".ram-cell"),
                _text(card, ".drive-cell"),
                traffic,
                price,
                "Currently not available" if "not-available" in card.classes else "Available",
            ]
        )
    return rows


def _cloud(source: str) -> list[list[str]]:
    if not source.strip():
        return []
    doc = html.fromstring(source)
    plans: dict[str, list[str]] = {}
    for card in doc.cssselect("main .matrix-card-group .card-item"):
        names = card.cssselect(".card-title")
        prices = card.cssselect(".price-wrapper .visually-hidden")
        if not names:
            continue
        name = " ".join(names[0].text_content().split())
        price = " ".join(prices[0].text_content().split()) if prices else ""
        badges = card.cssselect(".card-badge")
        availability = " ".join(badges[0].text_content().split()) if badges else ""
        if name and (name not in plans or price):
            plans[name] = [name, _price(price), availability]
    return list(plans.values())


class HetznerPricingRoute:
    name = "hetzner-pricing"
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        parts = urlsplit(url)
        path = parts.path.rstrip("/") + "/"
        if parts.scheme in ("http", "https") and parts.netloc == _HOST and path in _PATHS:
            return urlunsplit(("https", _HOST, path, parts.query, ""))
        return None

    async def run(self, ctx: RouteContext) -> RouteResult:
        dedicated = urlsplit(ctx.url).path == "/dedicated-rootserver/"
        rows: list[list[str]] = []

        async def read_dedicated(page: Page) -> None:
            for name, price in await page.evaluate(_DEDICATED_CARDS):
                text = " ".join(price.split())
                if ctx.mask:
                    text = ctx.mask(text)
                # The finder renders zero as a placeholder before pricing is available.
                rows.append([name, _price(text)])

        reply = await ctx.run_page(
            BrowserOpts(
                timeout_s=ctx.timeout_s,
                wait=ctx.opts.wait
                or PageWait(
                    selector=".product-list-element" if dedicated else ".matrix-card-group",
                    selector_timeout_ms=_SELECTOR_TIMEOUT_MS,
                ),
                capture=tuple(_CATALOGS) if dedicated else (),
                capture_ms=3000 if dedicated else 0,
                capture_any=True,
                capture_finish_reserve_s=0.5,
                skip_resources=frozenset({"image", "font", "media"}),
            ),
            read_dedicated if dedicated else None,
            within_route_deadline=True,
        )
        engine = ctx.browser_id
        if reply.status == "blocked" or reply.cloudflare_challenge or looks_blocked("", reply.html):
            return RouteResult("final", engine, block=True, reason="Hetzner pricing access blocked")
        if (
            reply.status != "ok"
            or self.target(reply.final_url) is None
            or (urlsplit(reply.final_url).path.rstrip("/") != urlsplit(ctx.url).path.rstrip("/"))
        ):
            return RouteResult("failed", engine, reason="Hetzner pricing page unavailable")
        missing_families = False
        if dedicated:
            catalog = _catalog(reply.captured)
            columns = ["Plan", "Starting monthly price (VAT basis not stated)"]
            if catalog:
                rendered = dict(rows)
                rows = [
                    [name, price or rendered.get(name, "")] for name, (price, _) in catalog.items()
                ]
                rows.extend(
                    [name, price] for name, price in rendered.items() if name not in catalog
                )
                if any(setup for _, setup in catalog.values()):
                    columns.append("Setup (VAT basis not stated)")
                    for row in rows:
                        row.append(catalog.get(row[0], ("", ""))[1])
            title = "Hetzner dedicated servers"
        else:
            source = ctx.mask(reply.html) if ctx.mask else reply.html
            rows, missing_families = await self._read_cloud(ctx, source)
            title = "Hetzner Cloud server types"
            columns = [
                "Type",
                "Family",
                "vCPU",
                "RAM",
                "Disk",
                "Included traffic",
                "Starting monthly price",
                "Availability",
            ]
            if not rows:
                rows = await asyncio.to_thread(_cloud, source)
                if rows:
                    title = "Hetzner Cloud plans"
                    columns = ["Plan", "Starting monthly price", "Availability"]
        if not rows:
            return RouteResult("failed", engine, reason="Hetzner plan cards did not load")

        warnings = []
        if dedicated and any(not row[1] for row in rows):
            warnings.append("Monthly prices did not load for some Hetzner plans")
        if missing_families:
            warnings.append("Server types did not load for some Hetzner Cloud families")
        if title == "Hetzner Cloud server types" and any(not all(row) for row in rows):
            warnings.append("Some Hetzner Cloud server details did not load")
        table = Table(title, columns, rows)
        return RouteResult(
            "partial" if warnings else "ok",
            engine,
            title=title,
            markdown=block_markdown(asdict(table)),
            blocks=[table],
            final_url=reply.final_url,
            warnings=warnings,
            no_cache=bool(warnings),
            evidence=facts(entries=entries((row[0], "") for row in rows)),
        )

    async def _read_cloud(self, ctx: RouteContext, source: str) -> tuple[list[list[str]], bool]:
        if not source.strip():
            return [], True
        links = html.fromstring(source).cssselect("main .matrix-card-group .card-item a[href]")
        paths = dict.fromkeys(link.get("href") for link in links if link.get("href") in _FAMILIES)

        async def read_family(path: str) -> list[list[str]]:
            url = _ORIGIN + path
            reply = await replace(ctx, url=url).run_page(
                BrowserOpts(
                    timeout_s=ctx.timeout_s,
                    wait=PageWait(
                        selector=".cloud-matrix-product", selector_timeout_ms=_SELECTOR_TIMEOUT_MS
                    ),
                    skip_resources=frozenset({"image", "font", "media"}),
                ),
                within_route_deadline=True,
            )
            if reply.status != "ok" or reply.final_url != url or reply.cloudflare_challenge:
                return []
            source = ctx.mask(reply.html) if ctx.mask else reply.html
            return await asyncio.to_thread(_cloud_types, source, _FAMILIES[path])

        families = await asyncio.gather(*(read_family(path) for path in paths))
        return [row for family in families for row in family], len(families) < len(
            _FAMILIES
        ) or not all(families)
