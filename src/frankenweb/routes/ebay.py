"""Read listing details and result cards on eBay pages."""

import asyncio
import re
from html import escape
from urllib.parse import parse_qs, urljoin, urlsplit

from lxml.etree import ParserError
from lxml.html import HtmlElement, fromstring

from .. import judge
from ..engines.base import BrowserOpts, request_cookies
from ..extraction import RouteFacts, amount, facts
from ..secrets import TokenHolder
from .base import Need, RouteContext, RouteResult, SessionError
from .ebay_api import EbayApi, marketplace, query, search_params
from .product_facts import parse_price

LOGIN_HINT = "Log in with /web:login ebay"
_HOSTS = {"ebay.com", "www.ebay.com", "ebay.co.uk", "www.ebay.co.uk"}
_ITEM_PATH = re.compile(r"/itm/(?:[^/]+/)?([0-9]{9,15})/?")
_TITLE = "h1.x-item-title__mainTitle, .x-item-title h1"
_CONDITION = "New|Pre-Owned|Used|Open box|Refurbished|For parts or not working"
_PRICE = re.compile(r"(?:US \$|\$|£|€|USD |GBP |EUR )[0-9][0-9,]*(?:\.[0-9]+)?(?: ?(?:/ea|each))?")
_SOLD_DATE = re.compile(r"^(?:sold|ended)\s+(.+\d)\s*$", re.I)


def _text(node: HtmlElement) -> str:
    return " ".join(node.text_content().split())


def _first(node: HtmlElement, selector: str) -> str:
    return next((text for el in node.cssselect(selector) if (text := _text(el))), "")


def _markdown(text: str) -> str:
    return re.sub(r"([\\`*_[\]])", r"\\\1", escape(text, quote=False))


def _item_id(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in _HOSTS:
            return ""
    except ValueError:
        return ""
    match = _ITEM_PATH.fullmatch(parts.path)
    return match[1] if match else ""


def _facts(html: str) -> RouteFacts:
    """The item facts of a listing page that read_page has read."""
    page = fromstring(html)
    details = dict(_details(page))
    text = details["Price"]
    price = parse_price(text) if _PRICE.fullmatch(text) else None
    return facts(
        identity=_first(page, _TITLE),
        price=amount(price) if price else None,
        currency=price.currency if price else None,
        seller=details["Seller"],
        delivery=details["Shipping"],
    )


def _details(page: HtmlElement) -> tuple[tuple[str, str], ...]:
    return (
        ("Price", _first(page, ".x-price-primary")),
        ("Condition", _first(page, ".x-item-condition-text")),
        ("Seller", _first(page, ".x-sellercard-atf__info__about-seller .ux-textspans--BOLD")),
        ("Shipping", _first(page, ".ux-labels-values--shipping .ux-labels-values__values-content")),
    )


def _listing(page: HtmlElement, item_id: str) -> tuple[str, str] | None:
    title = _first(page, _TITLE)
    if not title:
        return None
    details = (("Item ID", item_id), *_details(page))
    lines = [f"- {label}: {_markdown(value)}" for label, value in details if value]
    return title, "\n".join([f"# {_markdown(title)}", "", *lines])


def _card_link(card: HtmlElement, base: str) -> str:
    for link in card.cssselect("a.s-card__link[href], a.s-item__link[href]"):
        try:
            url = urljoin(base, link.get("href", ""))
        except ValueError:
            continue
        if item_id := _item_id(url):
            return f"https://{urlsplit(url).netloc.lower()}/itm/{item_id}"
    return ""


def _search(page: HtmlElement, url: str, sold: bool) -> tuple[str, str] | None:
    title = "eBay sold results" if sold else "eBay search results"
    if re.match(r"^0\s+results?\b", _first(page, ".srp-controls__count-heading"), re.I):
        return title, f"# {title}\n\nNo matching items."
    lines: dict[str, str] = {}
    for card in page.cssselect("li.s-item, li.s-card"):
        link = _card_link(card, url)
        name = _first(card, ".s-card__title, .s-item__title")
        name = re.sub(r"^New Listing\s*|\s*Opens in a new window or tab$", "", name).strip()
        if not link or not name or name == "Shop on eBay":
            continue
        item_id = _item_id(link)
        captions = [
            _text(el)
            for el in card.cssselect(
                ".s-card__caption .su-styled-text, .s-card__subtitle .su-styled-text, "
                ".s-card__attribute-row .su-styled-text, .s-item__caption--signal"
            )
        ]
        date = next((match[1] for text in captions if (match := _SOLD_DATE.match(text))), "")
        condition = _first(card, ".s-card__condition, .s-item__subtitle .SECONDARY_INFO") or next(
            (text for text in captions if re.match(rf"^(?:{_CONDITION})\b", text, re.I)), ""
        )
        shipping = _first(card, ".s-card__shipping, .s-item__shipping, .s-item__logisticsCost")
        if not shipping:
            shipping = next(
                (
                    text
                    for text in captions
                    if re.search(r"\b(?:shipping|delivery|postage)\b", text, re.I)
                ),
                "",
            )
        details = (
            ("Price", _first(card, ".s-card__price, .s-item__price")),
            ("Condition", condition),
            ("Shipping", shipping),
            ("Sold", date if sold else ""),
        )
        facts = "".join(f" | {label}: {_markdown(value)}" for label, value in details if value)
        lines.setdefault(item_id, f"- [{_markdown(name)}]({link}) (item {item_id}){facts}")
    if lines:
        return title, "\n".join([f"# {title}", "", *lines.values()])
    return None


def read_page(html: str, url: str) -> tuple[str, str] | None:
    """Return Markdown when the response contains the expected eBay page markup."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in _HOSTS:
        return None
    item_id = _item_id(url)
    if not item_id and parts.path != "/sch/i.html":
        return None
    try:
        page = fromstring(html)
        if item_id:
            return _listing(page, item_id)
        params = parse_qs(parts.query, max_num_fields=128)
    except ParserError, ValueError:
        return None
    return _search(page, url, sold="1" in params.get("LH_Sold", ()))


class EbayRoute:
    name = "ebay"
    needs: frozenset[Need] = frozenset()

    def __init__(self, tokens: TokenHolder | None = None) -> None:
        self._api = EbayApi(tokens) if tokens is not None else None

    def target(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc.lower() in _HOSTS:
            if parts.path == "/sch/i.html" or _item_id(url):
                return url
        return None

    async def run(self, ctx: RouteContext) -> RouteResult:
        params = query(ctx.url)
        item_id = _item_id(ctx.url)
        search = None if item_id else search_params(params, marketplace(ctx.url))
        if self._api is None or not (item_id or search):
            return await self._read_session(ctx)
        variation = params.get("var", [""])[0]
        # eBay writes var=0 for a listing without a selected variation.
        if not re.fullmatch(r"[0-9]{1,20}", variation) or not variation.strip("0"):
            variation = ""
        result = await self._api.run(ctx, item_id, search, variation)
        if result.status not in ("failed", "final") or ctx.browser is None:
            return result
        fallback = await self._read_session(ctx)
        # A listing missing from Browse can still be visible to a saved session.
        if result.status == "final":
            return fallback if fallback.status == "ok" else result
        fallback.warnings[:0] = result.warnings
        fallback.no_cache |= result.no_cache
        return fallback

    async def enrich(self, ctx: RouteContext, html: str, final_url: str) -> RouteResult | None:
        """The item facts of a listing page another step returned, for intent only."""
        item_id = _item_id(ctx.url)
        if ctx.opts.intent is None or not item_id or item_id != _item_id(final_url):
            return None
        if await asyncio.to_thread(read_page, html, final_url) is None:
            return None
        return RouteResult("ok", evidence=await asyncio.to_thread(_facts, html))

    async def _read_session(self, ctx: RouteContext) -> RouteResult:
        if ctx.browser is None:
            return RouteResult("failed", reason="no free browser for eBay session")
        store = ctx.sessions
        if store is None or not store.configured(ctx.session):
            return RouteResult("failed", reason="no saved session")
        try:
            session = await ctx.load_session()
        except SessionError:
            return RouteResult("failed", reason="session unavailable", no_cache=True)
        cookies = request_cookies(ctx.url, store.cookies_for(session, ctx.url)) if session else []
        if not cookies:
            return RouteResult(
                "failed", reason="no usable session", warnings=[LOGIN_HINT], no_cache=True
            )
        reply = await ctx.run_page(
            BrowserOpts(timeout_s=ctx.timeout_s, wait=ctx.opts.wait, cookies=cookies),
            authenticated=True,
            within_route_deadline=True,
        )
        verdict = judge.judge(reply, reply.markdown, reply.html, "rendered", ctx.thresholds)
        signin = urlsplit(urljoin(ctx.url, reply.redirect_to or reply.final_url))
        auth_rejected = signin.scheme == "https" and signin.hostname in {
            "signin.ebay.co.uk",
            "signin.ebay.com",
        }
        challenge = verdict.kind == "challenge" or reply.cloudflare_challenge
        if auth_rejected and not challenge:
            ctx.reject_session()
        if auth_rejected or challenge or reply.http_status in (401, 403, 429, 503):
            reason = "login required" if auth_rejected and not challenge else "eBay access blocked"
            return RouteResult("final", ctx.browser_id, reason=reason, block=True, no_cache=True)
        if (
            reply.status == "ok"
            and reply.http_status not in judge.FINAL_STATUSES
            and reply.final_url.startswith("https://")
            and request_cookies(reply.final_url, cookies)
        ):
            page = await asyncio.to_thread(read_page, reply.html, reply.final_url)
            if page:
                title, markdown = page
                evidence: RouteFacts = {}
                item_id = _item_id(ctx.url)
                same_page = item_id == _item_id(reply.final_url)
                if ctx.opts.intent is not None and item_id and same_page:
                    evidence = await asyncio.to_thread(_facts, reply.html)
                return RouteResult(
                    "ok",
                    ctx.browser_id,
                    title,
                    markdown,
                    final_url=reply.final_url,
                    cache_variant="session",
                    evidence=evidence,
                    # A page about something else proves nothing the caller asked for.
                    evidence_page=reply if same_page or ctx.opts.intent is None else None,
                )
        return RouteResult("failed", ctx.browser_id, reason="no eBay page details", no_cache=True)
