"""Read monthly prices from the rendered Hetzner plan cards."""

import asyncio
import re
from dataclasses import asdict
from urllib.parse import urlsplit, urlunsplit

from lxml import html

from ..engines.base import BrowserOpts, Page, PageWait
from ..envelope.render import block_markdown
from ..envelope.types import Table
from ..judge import looks_blocked
from .base import Need, RouteContext, RouteResult

_HOST = "www.hetzner.com"
_PATHS = {"/cloud/", "/dedicated-rootserver/"}
_MONEY = re.compile(r"(?:[€$]\s*\d[\d.,]*|\d[\d.,]*\s*[€$])")
_DEDICATED_CARDS = r"""() => {
    function priceText(node) {
        if (node.nodeType === Node.TEXT_NODE) return node.textContent;
        if (node.matches?.('style, script, [hidden], [aria-hidden="true"]')) return '';
        if (node.matches?.('slot')) {
            return node.assignedNodes({flatten: true}).map(priceText).join('');
        }
        return Array.from((node.shadowRoot ?? node).childNodes).map(priceText).join('');
    }
    return Array.from(document.querySelectorAll('.product-list-element')).flatMap(card => {
        const name = Array.from(card.querySelectorAll('*'))
            .map(node => node.textContent.trim())
            .find(text => /^(?:AX|EX|GEX|SX|DX)\d+$/.test(text));
        const monthly = card.querySelector('.product-price-sf ho-price-container.price');
        if (!name || !monthly) return [];
        const accessible = monthly.querySelector('.visually-hidden')?.textContent;
        return [[name, accessible || priceText(monthly)]];
    });
}"""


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
            plans[name] = [name, price if _MONEY.search(price) else "", availability]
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
                rows.append([name, text if _MONEY.search(text) else ""])

        reply = await ctx.run_page(
            BrowserOpts(
                timeout_s=ctx.timeout_s,
                wait=ctx.opts.wait or PageWait(ms=2800),
                skip_resources=frozenset({"image", "font", "media"}),
            ),
            read_dedicated if dedicated else None,
            within_route_deadline=True,
        )
        engine = ctx.browser_id
        if reply.status == "blocked" or reply.cloudflare_challenge or looks_blocked("", reply.html):
            return RouteResult("final", engine, block=True, reason="Hetzner pricing access blocked")
        if reply.status != "ok" or not self.target(reply.final_url):
            return RouteResult("final", engine, reason="Hetzner pricing page unavailable")
        if not dedicated:
            source = ctx.mask(reply.html) if ctx.mask else reply.html
            rows = await asyncio.to_thread(_cloud, source)
        if not rows:
            return RouteResult("final", engine, reason="Hetzner plan cards did not load")

        title = "Hetzner dedicated servers" if dedicated else "Hetzner Cloud plans"
        columns = ["Plan", "Starting monthly price"]
        if not dedicated:
            columns.append("Availability")
        incomplete = any(not row[1] for row in rows)
        table = Table(title, columns, rows)
        return RouteResult(
            "partial" if incomplete else "ok",
            engine,
            title=title,
            markdown=block_markdown(asdict(table)),
            blocks=[table],
            final_url=reply.final_url,
            warnings=["Monthly prices did not load for some Hetzner plans"] if incomplete else [],
            no_cache=incomplete,
        )
