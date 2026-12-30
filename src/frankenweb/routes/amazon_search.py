"""Read Amazon UK search results directly from the browser page."""

import asyncio
import re
from dataclasses import asdict
from urllib.parse import parse_qs, urlsplit, urlunsplit

from lxml.html import HtmlElement

from ..engines.base import BrowserOpts
from ..envelope.render import block_markdown
from ..envelope.types import LinkItem, Links, Table
from ..extraction import entries, facts
from . import amazon, product_facts
from .base import Need, RouteContext, RouteResult, SessionError

NAME = "amazon-search"
_HOSTS = {"www.amazon.co.uk", "amazon.co.uk"}
_COUNT = re.compile(
    r"\b(?:(?:\d[\d,]*\s*[-\u2013]\s*\d[\d,]*)\s+of\s+)?"
    r"(?:over\s+)?\d[\d,]*\s+results?\b",
    re.IGNORECASE,
)
_REVIEWS = re.compile(r"\(?([\d,]+)\)?(?: ratings?)?", re.IGNORECASE)
# The hidden label of an ad's title link starts with this.
_AD_PREFIX = re.compile(r"Sponsored Ad\s*[-\u2013\u2014]\s*", re.IGNORECASE)
_COLUMNS = ["Title", "Link", "Price", "Rating", "Reviews", "Delivery", "Sponsored"]


def _target(url: str) -> str | None:
    parts = urlsplit(url)
    if (
        parts.hostname not in _HOSTS
        or parts.path != "/s"
        or not any(term.strip() for term in parse_qs(parts.query).get("k", []))
    ):
        return None
    return urlunsplit(("https", "www.amazon.co.uk", parts.path, parts.query, ""))


def _title(card: HtmlElement) -> str:
    """The product's title, with the brand in front when the card shows it apart."""
    headings = card.xpath(".//h2")
    # The title is the heading that links to the product. A card can show the
    # brand as a heading of its own just before it.
    at = next((i for i, heading in enumerate(headings) if heading.xpath("ancestor::a|.//a")), None)
    if at is None:
        return product_facts._first_text(card, [".//h2", ".//h2/@aria-label"])
    title = product_facts._first_text(headings[at], [".", "@aria-label"])
    if ad := _AD_PREFIX.match(title):
        title = title[ad.end() :]
    brand = product_facts._first_text(headings[at - 1], ["."]) if at else ""
    if not title or not brand or re.match(rf"{re.escape(brand)}(?!\w)", title, re.IGNORECASE):
        return title
    return f"{brand} {title}"


def _rows(tree: HtmlElement, *, signed_in: bool = False) -> list[list[str]]:
    rows = []
    for card in tree.xpath(
        '//*[contains(concat(" ", normalize-space(@class), " "), " s-main-slot ")]'
        '//*[@data-component-type="s-search-result"][@data-asin]'
    ):
        asin = card.get("data-asin") or ""
        title = _title(card)
        if not amazon._ASIN.fullmatch(asin) or not title:
            continue
        price = product_facts._first_text(
            card,
            [
                './/*[@class and contains(concat(" ", normalize-space(@class), " "), " a-price ")'
                ' and not(@data-a-strike="true")]'
                '//*[contains(concat(" ", normalize-space(@class), " "), " a-offscreen ")]'
            ],
        )
        rating = product_facts._first_text(card, ['.//*[contains(@class,"a-icon-alt")]'])
        review_labels = card.xpath(
            './/*[@data-cy="reviews-block"]//@aria-label'
            ' | .//*[@data-cy="reviews-block"]//a//span[contains(@class,"a-size-base")]/text()'
        )
        review_count = next(
            (count[1] for label in review_labels if (count := _REVIEWS.fullmatch(label.strip()))),
            "",
        )
        delivery = " ".join(
            " ".join(message.text_content().split())
            for message in card.xpath(
                './/*[@data-cy="delivery-recipe"]//*[@data-cy="delivery-block"]'
                '//*[contains(@class, "-delivery-message")]'
            )
        ).strip()
        sponsored = bool(
            card.xpath(
                'self::*[contains(concat(" ", normalize-space(@class), " "), " AdHolder ")]'
                ' | .//*[@aria-label="Sponsored" or contains(@class,"puis-sponsored-label-text")]'
            )
        )
        rows.append(
            [
                title,
                f"https://www.amazon.co.uk/dp/{asin}",
                price,
                rating,
                review_count,
                product_facts.amazon_delivery(delivery)
                if signed_in
                else product_facts.delivery_text(delivery),
                *(["Yes" if product_facts.amazon_prime(card) else ""] if signed_in else []),
                "Yes" if sponsored else "",
            ]
        )
    return rows


def _search_page(html: str, *, signed_in: bool = False) -> tuple[str, list[list[str]]]:
    tree = product_facts.parse_html(html)
    if tree is None:
        return "", []
    product_facts.drop_code(tree)
    caption = ""
    for heading in tree.xpath(
        '//*[contains(concat(" ", normalize-space(@class), " "), " s-breadcrumb ")]'
        ' | //*[@data-component-type="s-result-info-bar"]'
    ):
        count = _COUNT.search(" ".join(heading.text_content().split()))
        if count:
            caption = count[0].replace("\u2013", "-")
            break
    return caption, _rows(tree, signed_in=signed_in)


class AmazonSearchRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"browser"})

    def target(self, url: str) -> str | None:
        return _target(url)

    async def run(self, ctx: RouteContext) -> RouteResult:
        info = await amazon.session_for(ctx)
        # A signed-in read uses a single HTTP request so a same-site redirect
        # cannot send the account cookies to a page outside this route.
        engine_id = ctx.fetcher_id if info.cookies else ctx.browser_id
        if info.cookies and not ctx.fetcher:
            return RouteResult(
                "final", engine_id, reason="Amazon search engine unavailable", no_cache=True
            )
        try:
            if info.cookies:
                reply = await ctx.get(
                    ctx.url, cookies=info.cookies, follow_redirects=False, page=True
                )
            else:
                opts = BrowserOpts(timeout_s=ctx.timeout_s, wait=ctx.opts.wait)
                reply = await ctx.run_page(opts, within_route_deadline=True)
        except SessionError:
            return RouteResult("final", engine_id, reason="Amazon session changed", no_cache=True)

        if info.cookies and (barrier := amazon.session_barrier(ctx.url, reply)):
            return amazon.session_blocked(ctx, engine_id, auth_rejected=barrier == "login required")
        if amazon._challenge(reply):
            return RouteResult(
                "final", ctx.browser_id, reason="Amazon access challenge", block=True, no_cache=True
            )
        if reply.status != "ok" or reply.redirect_to or not _target(reply.final_url):
            return RouteResult(
                "final", engine_id, reason="Amazon search page unavailable", no_cache=True
            )
        logged_in = bool(info.cookies and amazon.page_login(reply.html) == amazon.LOGGED_IN)
        html = (
            await asyncio.to_thread(amazon.scrub_session_page, reply.html)
            if info.cookies
            else reply.html
        )
        html = ctx.mask(html) if ctx.mask else html
        count, rows = await asyncio.to_thread(_search_page, html, signed_in=logged_in)
        if not rows and count != "0 results":
            return RouteResult(
                "final", engine_id, reason="Amazon returned no search cards", no_cache=True
            )
        title = "Amazon search results"
        if count:
            title += f" ({count})"
        login = amazon.LOGGED_IN if logged_in else amazon.LOGGED_OUT
        prices = amazon.session_line(login, info)
        columns = [*_COLUMNS[:-1], "Prime", _COLUMNS[-1]] if logged_in else _COLUMNS
        table = Table(title, columns, rows)
        return RouteResult(
            "ok",
            engine_id,
            title=title,
            markdown=f"{prices}\n\n{block_markdown(asdict(table))}",
            blocks=[Links([LinkItem(row[0], row[1]) for row in rows]), table],
            final_url=reply.final_url,
            no_cache=info.configured and not logged_in,
            cache_variant="session" if logged_in else "",
            evidence=facts(
                entries=entries((row[0], row[1]) for row in rows), total=None if rows else 0
            ),
        )
