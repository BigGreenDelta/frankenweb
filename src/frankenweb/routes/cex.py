"""Public CeX UK search cards and the direct search API."""

import asyncio
import json
import re
from dataclasses import asdict
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from lxml import html

from ..engines.base import BrowserOpts, Page
from ..envelope.render import block_markdown
from ..envelope.types import Table
from ..extraction import entries, facts
from ..judge import looks_blocked
from .base import Need, RouteContext, RouteResult

_SITE = "https://uk.webuy.com"
_API = "wss2.cex.uk.webuy.io"
_CARD = '//*[contains(concat(" ",normalize-space(@class)," ")," search-product-card ")]'
_EMPTY = "cx-no-results"
_READY = f".search-product-card, .{_EMPTY} .page-heading"
_PRICE = re.compile(r"£\s*[\d,]+(?:\.\d{2})?")
_GRADE = re.compile(r"(?:,\s*|\bGrade\s+)([ABCFS])$", re.I)
_TRADE_IN = re.compile(r"\b(?:trade-in|we buy|cash|voucher)\b", re.I)
_QUOTE_SUFFIX = re.compile(r"^\s*(?:in\s+|for\s+)?(?:cash|voucher|trade-in)\b", re.I)
_WORD = re.compile(r"[^\W_]+")
_LETTER_DIGIT = re.compile(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])")
_STOCK = re.compile(
    r"\b(?:out of stock(?: online)?|(?<![£\d.,])\d+ in stock(?: online)?|"
    r"in stock(?: online)?|available (?:online|in store)|unavailable online)\b",
    re.I,
)


def _target(url: str, host: str, path: str, query: str) -> str | None:
    parts = urlsplit(url)
    terms = parse_qs(parts.query).get(query, [])
    if (
        parts.scheme in ("http", "https")
        and parts.netloc == host
        and parts.path.rstrip("/") == path.rstrip("/")
        and any(term.strip() for term in terms)
    ):
        return urlunsplit(("https", host, path, parts.query, ""))
    return None


def _cards(tree: html.HtmlElement) -> list[list[str]]:
    rows: list[list[str]] = []
    for card in tree.xpath(_CARD):
        links = card.xpath('.//a[starts-with(@href,"/product-detail?")]')
        if not links:
            continue
        link = links[0]
        ident = parse_qs(urlsplit(link.get("href")).query).get("id", [""])[0]
        names = [
            " ".join(anchor.text_content().split())
            for anchor in links
            if anchor.get("href") == link.get("href")
        ]
        names += link.xpath("@title|.//img/@alt")
        name = next((name for name in names if name), "")
        if not ident or not name:
            continue
        text = " ".join(" ".join(card.itertext()).split())
        # Product titles can themselves contain a price or words like "Cash".
        details = card.xpath(".//text()[normalize-space(.) != $name]", name=name)
        main_prices = card.find_class("product-main-price")
        price = _price_text(main_prices[0].text_content()) if main_prices else _sell_price(details)
        grades = card.find_class("grade-letter")
        grade = _GRADE.search(name)
        grade_letter = grade[1] if grade else ""
        if grades:
            grade_letter = grades[0].text_content().strip() or grade_letter
        stock = _STOCK.search(text)
        rows.append(
            [
                name,
                grade_letter.upper(),
                price,
                stock[0] if stock else "",
                f"{_SITE}/product-detail?{urlencode({'id': ident})}",
            ]
        )
    return rows


def _sell_price(details: list[str]) -> str:
    before_quotes = []
    for detail in details:
        label = _TRADE_IN.search(detail)
        if label is None:
            before_quotes.append(detail)
        else:
            prefix = detail[: label.start()]
            before_quotes.append(prefix)
            before_label = " ".join(before_quotes)
            # A quote's suffix can be in a separate text node. A label with its
            # own following amount can also start a new quote.
            suffix = detail[label.start() :]
            for amount in _PRICE.finditer(before_label):
                same_node = amount.start() >= len(before_label) - len(prefix)
                if (same_node or not _PRICE.search(suffix)) and _QUOTE_SUFFIX.match(
                    before_label[amount.end() :] + suffix
                ):
                    before_label = before_label[: amount.start()]
                    break
            return _price_text(before_label)
    return _price_text(" ".join(before_quotes))


def _price_text(text: str) -> str:
    price = _PRICE.search(text)
    return "".join(price[0].split()) if price else ""


def _terms(text: str) -> list[str]:
    return _WORD.findall(_LETTER_DIGIT.sub(" ", text.casefold()))


def _search_results(source: str) -> tuple[list[list[str]], bool]:
    if not source.strip():
        return [], False
    tree = html.fromstring(source)
    empty = any(container.find_class("page-heading") for container in tree.find_class(_EMPTY))
    return _cards(tree), empty


class CexSearchRoute:
    name = "cex-search"
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        return _target(url, "uk.webuy.com", "/search/", "stext")

    async def run(self, ctx: RouteContext) -> RouteResult:
        loop = asyncio.get_running_loop()
        deadline = ctx.limit.when() if ctx.limit else None
        if deadline is None:
            deadline = loop.time() + ctx.timeout_s

        async def wait_for_results(page: Page) -> None:
            # Leave time for the browser to read the DOM and close its context.
            wait_until = deadline - 0.5
            if wait_until <= loop.time():
                return
            try:
                async with asyncio.timeout_at(wait_until):
                    await page.wait_for_selector(_READY, timeout=0)
            except TimeoutError:
                pass

        reply = await ctx.run_page(
            BrowserOpts(
                timeout_s=ctx.timeout_s,
                wait=ctx.opts.wait,
                skip_resources=frozenset({"image", "font", "media"}),
            ),
            None if ctx.opts.wait and ctx.opts.wait.explicit else wait_for_results,
            within_route_deadline=True,
        )
        engine = ctx.browser_id
        if reply.status == "blocked" or reply.cloudflare_challenge or looks_blocked("", reply.html):
            return RouteResult("final", engine, block=True, reason="CeX search access blocked")
        if reply.status != "ok" or not self.target(reply.final_url):
            return RouteResult("failed", engine, reason="CeX search page unavailable")
        source = ctx.mask(reply.html) if ctx.mask else reply.html
        rows, empty = await asyncio.to_thread(_search_results, source)
        title = "CeX UK search results"
        query = next(
            term.strip() for term in parse_qs(urlsplit(ctx.url).query)["stext"] if term.strip()
        )
        if rows:
            terms = set(_terms(query))
            for row in rows:
                matches = bool(terms) and terms.issubset(_terms(row[0]))
                row.append("Yes" if matches else "No")
            caption = title
            if any(not row[3] for row in rows):
                caption += ". Blank Stock means CeX does not show stock on those cards."
            table = Table(
                caption, ["Box name", "Grade", "Sell price", "Stock", "URL", "Matches query"], rows
            )
            warnings = []
            if all(row[-1] == "No" for row in rows):
                warnings.append(f"No CeX results match {query}; the cards shown are related items")
            if any(not row[2] for row in rows):
                warnings.append("CeX did not show a sell price for some cards")
            return RouteResult(
                "partial" if warnings else "ok",
                engine,
                title=title,
                markdown=block_markdown(asdict(table)),
                blocks=[table],
                final_url=reply.final_url,
                warnings=warnings,
                evidence=facts(entries=entries((row[0], row[4]) for row in rows)),
            )
        message = f"No CeX results match {query}" if empty else "CeX results did not load in time"
        return RouteResult(
            "ok" if empty else "partial",
            engine,
            title=title,
            markdown=message,
            final_url=reply.final_url,
            warnings=[] if empty else [message],
            no_cache=not empty,
            evidence=facts(entries=() if empty else None),
        )


class CexApiRoute:
    name = "cex-search-api"
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        return _target(url, _API, "/v3/boxes", "q")

    async def run(self, ctx: RouteContext) -> RouteResult:
        reply = await ctx.get(
            ctx.url,
            raw=True,
            follow_redirects=False,
            user_agent="frankenweb",
            headers={"Origin": _SITE, "Referer": f"{_SITE}/", "Accept": "application/json"},
        )
        engine = ctx.fetcher_id
        sample = (reply.raw or b"")[:6000].lower()
        if reply.cloudflare_challenge or b"attention required! | cloudflare" in sample:
            reason = "CeX search API blocked by Cloudflare"
        elif reply.status == "blocked":
            reason = "CeX search API denied access"
        else:
            try:
                if reply.status == "ok" and "json" in reply.content_type:
                    data = json.loads(reply.raw or b"")
                    source = json.dumps(data, ensure_ascii=False, indent=2)
                    if ctx.mask:
                        source = ctx.mask(source)
                    markdown = f"```json\n{source}\n```"
                    return RouteResult("ok", engine, title="CeX UK search API", markdown=markdown)
            except ValueError, RecursionError:
                pass
            return RouteResult("final", engine, reason="CeX search API returned no usable JSON")
        status = f" (HTTP {reply.http_status})" if reply.http_status else ""
        return RouteResult("final", engine, block=True, reason=reason + status)
