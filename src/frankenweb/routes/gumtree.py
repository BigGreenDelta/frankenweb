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
from typing import Any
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
# First path parts of the category lists. A UK-wide one has no "uk" before its last part.
_SECTIONS = {
    "for-sale",
    "cars-vans-motorbikes",
    "flats-houses",
    "business-services",
    "jobs",
    "community",
    "pets",
}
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


def _segments(url: str) -> list[str]:
    return [part for part in urlsplit(url).path.split("/") if part]


def _is_result_path(segments: list[str]) -> bool:
    """A search: /search, or the country before the place and the words."""
    return segments == ["search"] or (bool(segments) and "uk" in segments[:-1])


def _may_be_category(segments: list[str]) -> bool:
    """A UK-wide category list, or another page of the same section."""
    return len(segments) >= 2 and segments[0] in _SECTIONS and not _is_result_path(segments)


def _target(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.netloc.lower() not in _HOSTS:
        return None
    segments = _segments(url)
    if segments[:1] == ["p"] or not (_is_result_path(segments) or _may_be_category(segments)):
        return None
    return urlunsplit(("https", "www.gumtree.com", parts.path, parts.query, ""))


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    # A lone surrogate cannot be written out as UTF-8.
    return " ".join(value.encode("utf-8", "replace").decode().split())


def _shown_prices(source: str) -> dict[str, str]:
    """What each card shows as its price, by the ad's path: FREE, for one."""
    shown: dict[str, str] = {}
    for card in html.fromstring(source).xpath(_CARD):
        path = card.xpath('string(.//a[@data-q="search-result-anchor"]/@href)')
        texts = card.xpath('.//*[@data-q="tile-price"]//text()[not(ancestor::style)]')
        shown[path] = _text("".join(texts))
    return shown


def _attribute(ad: dict, key: str) -> str:
    """The ad's value for one of its attributes: a job's pay, for one."""
    attributes = ad.get("attributes") or []
    return next((_text(item.get("value")) for item in attributes if item.get("key") == key), "")


def _results_page(source: str) -> object:
    """The results part of the page's state, or None when the page holds none."""
    state = _STATE.search(source)
    if state is None:
        return None
    try:
        return json.loads(unquote(state[1]))["resultsPage"]
    except KeyError, TypeError, ValueError, RecursionError:
        return None


def _results(source: str, found: Any) -> _Results | None:
    """The page's results, or None when its state has another shape."""
    try:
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
            price = _text(ad.get("price")) or _attribute(ad, "salary_text")
            if price in ("", "£0.00"):
                if shown is None:
                    shown = _shown_prices(source)
                price = shown.get(path) or price or "Not shown"
            if vat := _attribute(ad, "vat"):
                price += f" ({vat})"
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
    except AttributeError, KeyError, TypeError, ValueError, OverflowError:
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
            # A section address may be no search at all: the chain says what it is.
            kind = "failed" if _may_be_category(_segments(ctx.url)) else "final"
            return RouteResult(
                kind, engine, reason="Gumtree search page unavailable", no_cache=True
            )
        source = ctx.mask(reply.html) if ctx.mask else reply.html
        results_page = await asyncio.to_thread(_results_page, source)
        # A section also has pages that are not lists: those go to the chain.
        if results_page is None and _may_be_category(_segments(ctx.url)):
            return RouteResult("failed", engine, reason="Gumtree page is not a result list")
        found = None
        if results_page is not None:
            found = await asyncio.to_thread(_results, source, results_page)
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
