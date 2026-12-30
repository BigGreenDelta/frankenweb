"""Read Gumtree search results from the state the page carries.

The HTML of a results page holds its ads twice: as cards and as URL-encoded JSON in
window.clientData. The JSON has one record per ad, so it is the source here. The
cards are read only for the words shown instead of a price.

Point callers to the path form (/uk/srpsearch+dyson+v8): robots.txt disallows
/search and addresses with a query for automated clients.
"""

import asyncio
import json
import re
from dataclasses import asdict, dataclass
from urllib.parse import unquote, urlsplit, urlunsplit

from lxml import html

from ..envelope.render import block_markdown
from ..envelope.types import LinkItem, Links, Table
from ..extraction import entries, facts
from ..judge import looks_blocked
from .base import Need, RouteContext, RouteResult

NAME = "gumtree-search"
_SITE = "https://www.gumtree.com"
_HOSTS = {"www.gumtree.com", "gumtree.com"}
_STATE = re.compile(r'window\.clientData = "([^"]*)"')
_CARD = '//*[@data-q="search-result"]'
_COLUMNS = ["Title", "Link", "Price", "Place", "Posted", "Featured"]


@dataclass(frozen=True)
class _Results:
    rows: list[list[str]]
    total: int
    page: int
    pages: int
    next_url: str
    nearby: int


def _target(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.netloc.lower() not in _HOSTS:
        return None
    segments = [part for part in parts.path.split("/") if part]
    # Result lists are /search or have the country before the place and the words.
    if not segments or segments[0] == "p" or (segments != ["search"] and "uk" not in segments[:-1]):
        return None
    return urlunsplit(("https", "www.gumtree.com", parts.path, parts.query, ""))


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _shown_prices(source: str) -> dict[str, str]:
    """What each card shows as its price, by the ad's path: FREE, for one."""
    shown: dict[str, str] = {}
    for card in html.fromstring(source).xpath(_CARD):
        path = card.xpath('string(.//a[@data-q="search-result-anchor"]/@href)')
        texts = card.xpath('.//*[@data-q="tile-price"]//text()[not(ancestor::style)]')
        shown[path] = _text("".join(texts))
    return shown


def _results(source: str) -> _Results | None:
    """The page's results, or None when its state is absent or has another shape."""
    state = _STATE.search(source)
    if state is None:
        return None
    try:
        found = json.loads(unquote(state[1]))["resultsPage"]
        total = int(found["searchResultAbundance"])
        paging = found["adsPagination"]
        page, pages = int(paging["currentPage"]), int(paging["numberOfPages"])
        next_path = str(paging.get("pagePath") or "").replace("{PAGE}", str(page + 1))
        rows: dict[str, list[str]] = {}
        shown: dict[str, str] | None = None
        for ad in found["searchAds"]:
            title, path = _text(ad.get("title")), _text(ad.get("path"))
            if not title or not path.startswith("/p/"):
                continue
            price = _text(ad.get("price"))
            if price in ("", "£0.00"):
                if shown is None:
                    shown = _shown_prices(source)
                price = shown.get(path) or price or "Not shown"
            row = rows.setdefault(
                path,
                [
                    title,
                    f"{_SITE}{path}",
                    price,
                    _text(ad.get("location")),
                    _text(ad.get("postedDate")),
                    "",
                ],
            )
            if ad.get("featured"):
                row[-1] = "Yes"
        nearby = len((found.get("nearbyAds") or {}).get("ads") or [])
    except AttributeError, KeyError, TypeError, ValueError, RecursionError:
        return None
    has_next = page < pages and next_path.startswith("/")
    return _Results(
        list(rows.values()), total, page, pages, f"{_SITE}{next_path}" if has_next else "", nearby
    )


class GumtreeSearchRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        return _target(url)

    async def run(self, ctx: RouteContext) -> RouteResult:
        reply = await ctx.get(ctx.url, page=True)
        engine = ctx.fetcher_id
        if reply.status == "blocked" or reply.cloudflare_challenge or looks_blocked("", reply.html):
            return RouteResult(
                "final", engine, block=True, reason="Gumtree search access blocked", no_cache=True
            )
        if (
            reply.status != "ok"
            or reply.http_status != 200
            or urlsplit(reply.final_url).netloc.lower() not in _HOSTS
        ):
            return RouteResult(
                "final", engine, reason="Gumtree search page unavailable", no_cache=True
            )
        source = ctx.mask(reply.html) if ctx.mask else reply.html
        found = await asyncio.to_thread(_results, source)
        # The chain would give the site menu and one cut-off ad as a good page.
        if found is None or (found.total and not found.rows):
            return RouteResult(
                "final", engine, reason="Gumtree search results could not be read", no_cache=True
            )
        title = f"Gumtree search results ({found.total:,} ads)"
        blocks: list[Links | Table] = []
        if found.rows:
            table = Table(title, _COLUMNS, found.rows)
            line = f"Page {found.page} of {found.pages}."
            if found.next_url:
                line += f" Next page: {found.next_url}"
            lines = [line, block_markdown(asdict(table))]
            blocks = [Links([LinkItem(row[0], row[1]) for row in found.rows]), table]
        else:
            lines = ["No results for this Gumtree search."]
        if found.nearby:
            lines.append(f"Gumtree also shows {found.nearby} ads from further away, not listed.")
        return RouteResult(
            "ok",
            engine,
            title=title,
            markdown="\n\n".join(lines),
            blocks=[*blocks],
            final_url=reply.final_url,
            evidence=facts(
                entries=entries((row[0], row[1]) for row in found.rows),
                total=None if found.rows else 0,
            ),
        )
