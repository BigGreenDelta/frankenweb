"""Amazon UK product pages: product facts and every variant with its own price.

A product page with variants (colour, size, style, ...) prices only the selected
one in its HTML. Its "twister" script holds the rest of the family: which ASIN is
which option (dimensionToAsinMap, variationValues, dimensionValuesDisplayData) and
the query string the page uses for its own swatch price call (ajaxUrlParams). The
swatches start empty and the page fills them from
/gp/product/ajax/twisterDimensionSlotsDefault, eight ASINs per call. This route does
the same: it reads the twister data from the page, asks that endpoint for the
variants' prices in batches of eight, and gives a variants table and block.

The route fetches the page with the http step's engine (with the amazon session's
cookies when one is configured). A page frame without the product, a challenge or
an error answer hands over to the chain, which skips its http step (the route has
just asked) and goes on; when another step returns the product page, enrich() adds
the same facts and variants to it. A challenge or sign-in wall on a signed-in
request ends the read.

The price calls go out one at a time across the process, a random 0.5 to 1.5 s
apart, and public answers are kept in memory for five minutes. At most MAX_PRICED
variants are priced per page.

Whose prices the sheet shows is read from the page itself (the account greeting),
never from the config alone: a browser step carries no session, and its sheet must
not claim one.
"""

import asyncio
import json
import random
import re
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlparse

from lxml import html as lxml_html

from .. import extraction, judge
from ..engines.base import Cookies, EngineReply, request_cookies
from ..envelope import budget
from ..envelope.types import Block, Price, ProductFacts, VariantRow, Variants, price_label
from ..sessions import SITES, has_login_cookie
from . import product_facts
from .base import Need, RouteContext, RouteResult, SessionError

NAME = "amazon-variants"
_AMAZON_HOST = re.compile(r"(^|\.)amazon\.[a-z.]+$")
_UK_HOST = re.compile(r"(^|\.)amazon\.co\.uk$")
_PRODUCT_PATH = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})")
_ASIN = re.compile(r"^[A-Z0-9]{10}$")
# Amazon UK may send /dp/<ASIN> through /clp/<ASIN> and back to /dp/<ASIN>?... (#127).
_LANDING_PATH = re.compile(r"^/clp/([A-Z0-9]{10})(?:/|$)")
# That takes two hops; a signed-in read may get a few more on the way (#182).
MAX_PRODUCT_HOPS = 5
# The query Amazon itself adds when it leaves /clp for the normal product page. Asked
# for directly, /dp/<ASIN> with it answers without the /clp hop (checked 2026-12-29).
FULL_PAGE = "?plpRedirect=mhFallback"
SESSION_BLOCKED = "Amazon rejected the signed-in request"
_GREETING = re.compile(r'id="nav-link-accountList-nav-line-1"[^>]*>\s*([^<]*)<')

SLOT_PATH = "/gp/product/ajax/twisterDimensionSlotsDefault"
# The page's own script asks for eight ASINs per call.
BATCH = 8
# Variants priced per page; a larger family lists the rest without a price.
MAX_PRICED = 48
GAP_MIN_S, GAP_MAX_S = 0.5, 1.5
SLOT_TIMEOUT_S = 15.0
SLOT_TTL_S = 300.0

# Patchable in tests.
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
_uniform: Callable[[float, float], float] = random.uniform
_clock: Callable[[], float] = time.monotonic

# Whose prices a sheet shows.
LOGGED_IN = "logged_in"
LOGGED_OUT = "logged_out"


def product_asin(url: str) -> str | None:
    """The ASIN of an Amazon product page URL, or None."""
    parts = urlparse(url)
    if not _AMAZON_HOST.search(parts.hostname or ""):
        return None
    found = _PRODUCT_PATH.search(parts.path or "")
    return found.group(1) if found else None


def uk_product(url: str) -> bool:
    """True for an amazon.co.uk product page."""
    return bool(product_asin(url) and _UK_HOST.search(urlparse(url).hostname or ""))


def _uk_https(url: str) -> bool:
    """An address that may get the session's cookies: https on Amazon UK itself."""
    parts = urlparse(url)
    return parts.scheme == "https" and parts.netloc.lower() in ("amazon.co.uk", "www.amazon.co.uk")


def _same_product(requested: str, final: str) -> bool:
    return _uk_https(final) and product_asin(final) == product_asin(requested)


def _asked_page(requested: str, final: str) -> bool:
    """The asked product's own page, or its /clp/<ASIN> landing form."""
    if _same_product(requested, final):
        return True
    found = _LANDING_PATH.search(urlparse(final).path)
    return _uk_https(final) and found is not None and found.group(1) == product_asin(requested)


def _unexpected(url: str) -> str:
    """The failure reason for a wrong destination: its path (and its origin when that
    is not Amazon UK), never the query."""
    parts = urlparse(url)
    origin = "" if _uk_https(url) else f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"
    return f"unexpected product destination: {origin}{parts.path or '/'}"[:300]


def product_shell(url: str, html: str) -> bool:
    """True when an Amazon product page came back without its product.

    Amazon now and then answers a plain HTTP client with the page frame only: the
    header, footer and an empty dp-container, but no centre column, no title and no
    price. Its text passes every length check.
    """
    if not html or not product_asin(url):
        return False
    return (
        'id="dp-container"' in html and 'id="productTitle"' not in html and 'id="ppd"' not in html
    )


# ---------------------------------------------------------------- twister data


@dataclass
class Variant:
    asin: str
    values: list[str]  # one value per dimension, in the order of Twister.labels
    state: str = ""  # SELECTED / AVAILABLE / UNAVAILABLE where the page says
    price: str = ""
    was: str = ""
    priced: bool = False  # the price call answered for this ASIN
    offer: Price | None = None


@dataclass
class Twister:
    current: str
    parent: str
    labels: list[str]
    variants: list[Variant]
    ajax_params: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _json_after(text: str, key: str) -> Any:
    """The JSON value that follows "key" : in a script, or None."""
    found = re.search(r'"%s"\s*:\s*' % re.escape(key), text)  # noqa: UP031
    if not found:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text, found.end())
    except ValueError:
        return None
    return value


_JS_STRINGS = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _ajax_params(block: str) -> str:
    """ajaxUrlParams: string literals joined with + in the script."""
    found = re.search(r'"ajaxUrlParams"\s*:\s*((?:"(?:[^"\\]|\\.)*"\s*\+?\s*)+)', block)
    if not found:
        return ""
    joined = "".join(_JS_STRINGS.findall(found.group(1)))
    # Only a query string: no spaces, quotes or markup.
    return joined if re.fullmatch(r"[&=%\w.\-~,+]*", joined) else ""


def _twister_block(html: str) -> str:
    start = html.find("twister-js-init-dpx-data")
    if start < 0:
        return ""
    end = html.find("return dataToReturn", start)
    return html[start : end if end > 0 else start + 200_000]


def _sorted_dimensions(html: str) -> dict[str, list[Any]]:
    """The dimensions and swatches in the page's sort-filter widget."""
    found = re.search(
        r'data-a-state="\{&quot;key&quot;:&quot;desktop-twister-sort-filter-data&quot;\}">',
        html,
    )
    if not found:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html[found.end() :].lstrip())
    except ValueError:
        return {}
    dims = data.get("sortedDimValuesForAllDims") if isinstance(data, dict) else None
    if not isinstance(dims, dict):
        return {}
    return {name: values for name, values in dims.items() if isinstance(values, list)}


def _states(html: str) -> dict[str, str]:
    """ASIN -> swatch state from one-dimension pages."""
    dims = _sorted_dimensions(html)
    if len(dims) != 1:
        return {}
    out = {}
    for item in next(iter(dims.values())) or []:
        if isinstance(item, dict) and item.get("defaultAsin"):
            out[str(item["defaultAsin"])] = str(item.get("dimensionValueState") or "")
    return out


def _dimension_label(name: str, labels: dict) -> str:
    default = {"color_name": "Colour Name", "size_name": "Size Name"}.get(
        name, name.removesuffix("_name").replace("_", " ").title()
    )
    return str(labels.get(name) or default)


def _swatch_twister(html: str, current: str) -> Twister | None:
    """Use visible swatches when the page omits the full variation matrix."""
    dims = _sorted_dimensions(html)
    if not dims:
        return None
    tree = product_facts.parse_html(html)
    inline = (
        {
            node.get("data-asin"): _slot_tree_price(node)
            for node in tree.xpath('//*[starts-with(@id,"inline-twister-row-")]//li[@data-asin]')
        }
        if tree is not None
        else {}
    )
    variants: dict[str, Variant] = {}
    labels = [_dimension_label(name, {}) for name in dims]
    for index, items in enumerate(dims.values()):
        for item in items:
            if not isinstance(item, dict):
                continue
            asin = item.get("defaultAsin")
            name = item.get("dimensionValueDisplayText")
            if (
                not isinstance(asin, str)
                or not _ASIN.fullmatch(asin)
                or not isinstance(name, str)
                or not name.strip()
            ):
                continue
            swatch = variants.setdefault(asin, Variant(asin, [""] * len(labels)))
            swatch.values[index] = name
            swatch.state = (
                "SELECTED" if asin == current else str(item.get("dimensionValueState") or "")
            )
            price, was = inline.get(asin, ("", ""))
            if price:
                swatch.price, swatch.was = price, was
    return Twister(current, "", labels, list(variants.values())) if len(variants) > 1 else None


def _combo_key(key: str) -> tuple[int, ...]:
    try:
        return tuple(int(p) for p in key.split("_"))
    except ValueError:
        return (1 << 30,)


def twister(html: str) -> Twister | None:
    """The variant family of a product page, or None without twister data."""
    block = _twister_block(html)
    if not block:
        return None
    dims = _json_after(block, "dimensions")
    values = _json_after(block, "variationValues")
    combos = _json_after(block, "dimensionToAsinMap")
    display = _json_after(block, "dimensionValuesDisplayData")
    labels_map = _json_after(block, "variationDisplayLabels") or {}
    current = _json_after(block, "currentAsin") or ""
    parent = _json_after(block, "parentAsin") or ""
    if not isinstance(dims, list) or not dims:
        return None
    labels = [
        _dimension_label(str(d), labels_map if isinstance(labels_map, dict) else {}) for d in dims
    ]
    variants: list[Variant] = []
    seen: set[str] = set()
    if isinstance(combos, dict) and isinstance(values, dict):
        for key in sorted(combos, key=_combo_key):
            asin = str(combos[key])
            idx = _combo_key(key)
            if asin in seen or not _ASIN.match(asin) or len(idx) != len(dims):
                continue
            try:
                names = [values[d][i] for d, i in zip(dims, idx, strict=True)]
            except KeyError, IndexError, TypeError:
                continue
            names = [str(name).strip() if name is not None else "" for name in names]
            if not any(names):
                continue
            seen.add(asin)
            variants.append(Variant(asin, names))
    if isinstance(display, dict):
        # Fallback, and any ASIN the combination map missed.
        for asin, names in display.items():
            if asin in seen or not _ASIN.match(str(asin)) or not isinstance(names, list):
                continue
            names = [str(name).strip() if name is not None else "" for name in names]
            if any(names):
                seen.add(asin)
                variants.append(Variant(str(asin), names))
    if len(variants) < 2:
        return None
    states = _states(html)
    for v in variants:
        v.state = states.get(v.asin, "")
        if v.asin == current:
            v.state = "SELECTED"
    params = _ajax_params(block)
    return Twister(
        current=str(current),
        parent=str(parent),
        labels=labels,
        variants=variants,
        ajax_params=params,
    )


# ---------------------------------------------------------------- the price call


def slot_url(page_url: str, asins: list[str], landing: str, params: str) -> str:
    """The page's own swatch price call for up to eight ASINs."""
    parts = urlparse(page_url)
    origin = f"{parts.scheme or 'https'}://{parts.hostname}"
    asin_list = ",".join(quote(a) for a in asins)
    return (
        f"{origin}{SLOT_PATH}?isDimensionSlotsAjax=1&asinList={asin_list}"
        f"&vs=1&asin={quote(landing)}{params}&deviceType=web"
    )


def _slot_price(div: str) -> tuple[str, str]:
    """(price to pay, struck-out price) from one slot's HTML."""
    tree = product_facts.parse_html(div)
    if tree is None:
        return "", ""
    return _slot_tree_price(tree)


def _slot_tree_price(tree: Any) -> tuple[str, str]:
    def first(xp: str) -> str:
        for node in tree.xpath(xp):
            text = " ".join(node.text_content().split())
            if text:
                return text
        return ""

    price = first(
        './/*[contains(@class,"apex-pricetopay-value")]/span[@aria-hidden="true"]'
    ) or first(
        './/*[contains(@class,"apex-pricetopay-value")]/span[contains(@class,"a-offscreen")]'
    )
    was = first(
        './/*[contains(@class,"apex-basisprice-value")]/span[@aria-hidden="true"]'
    ) or first(
        './/*[contains(@class,"apex-basisprice-value")]/span[contains(@class,"a-offscreen")]'
    )
    return price, (was if was and was != price else "")


def parse_slots(text: str) -> dict[str, tuple[str, str]]:
    """ASIN -> (price, was) from a slot answer (JSON parts split by &&&)."""
    out: dict[str, tuple[str, str]] = {}
    for part in (text or "").split("&&&"):
        part = part.strip()
        if not part:
            continue
        try:
            data = json.loads(part)
        except ValueError:
            continue
        if not isinstance(data, dict) or not data.get("ASIN"):
            continue
        content = (data.get("Value") or {}).get("content") or {}
        if not isinstance(content, dict):
            continue
        price, was = _slot_price(str(content.get("twisterSlotDiv") or ""))
        if not price:
            raw = (content.get("twisterSlotJson") or {}).get("price")
            price = f"{raw:.2f}" if isinstance(raw, int | float) else ""
        out[str(data["ASIN"])] = (price, was)
    return out


class _Turns:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.last: float | None = None


# One queue per event loop: an asyncio.Lock belongs to the loop it runs on.
_turns: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Turns] = weakref.WeakKeyDictionary()


async def _wait_turn() -> None:
    """Let price calls out one at a time, a random gap apart, process-wide."""
    loop = asyncio.get_running_loop()
    turns = _turns.get(loop)
    if turns is None:
        turns = _turns[loop] = _Turns()
    async with turns.lock:
        if turns.last is not None:
            delay = turns.last + _uniform(GAP_MIN_S, GAP_MAX_S) - _clock()
            if delay > 0:
                await _sleep(delay)
        turns.last = _clock()


# (ASIN, page login verdict) -> (time, price, was). In memory only.
_answers: dict[tuple[str, str | None], tuple[float, str, str]] = {}

type SlotFetcher = Callable[[str, Cookies | None], Awaitable[EngineReply | None]]


class PriceBlocked(Exception):
    """Stop at a blocked price batch, carrying any sign-in rejection."""

    def __init__(self, *, auth_rejected: bool = False) -> None:
        self.auth_rejected = auth_rejected


async def price_variants(
    page_url: str,
    tw: Twister,
    fetcher: SlotFetcher,
    cookies: Cookies | None = None,
    login: str | None = None,
    *,
    isolated: bool = False,
) -> list[str]:
    """Fill in price/was of the variants; returns the problems seen."""
    # The selected variant too, so every row has a price from one source.
    wanted = sorted(tw.variants, key=lambda v: v.asin != tw.current)[:MAX_PRICED]
    by_asin = {v.asin: v for v in tw.variants}
    problems: list[str] = []
    landing = tw.current or (wanted[0].asin if wanted else "")
    now = _clock()
    todo = []
    for v in wanted:
        kept = None if cookies or isolated else _answers.get((v.asin, login))
        if kept and now - kept[0] < SLOT_TTL_S:
            v.price, v.was, v.priced = kept[1], kept[2], True
        else:
            todo.append(v)
    for start in range(0, len(todo), BATCH):
        await _wait_turn()
        batch = [v.asin for v in todo[start : start + BATCH]]
        url = slot_url(page_url, batch, landing, tw.ajax_params)
        try:
            reply = await fetcher(url, cookies)
        except PriceBlocked:
            raise
        except Exception as exc:  # noqa: BLE001 - the table stands without prices
            problems.append(f"price call failed ({type(exc).__name__})")
            continue
        if reply is None:
            problems.append("session unavailable for the price call")
            continue
        if reply.http_status != 200:
            problems.append(f"price call answered HTTP {reply.http_status}")
            continue
        if reply.status != "ok":
            problems.append("price call failed")
            continue
        if reply.final_url != url:
            problems.append("unexpected price call destination")
            continue
        text = reply.raw.decode("utf-8", "replace") if reply.raw is not None else reply.html
        prices = parse_slots(text)
        for asin in batch:
            v = by_asin[asin]
            v.price, v.was = prices.get(asin, ("", ""))
            v.priced = True  # asked and answered, priced or not
            if v.price and not cookies and not isolated:
                _answers[(asin, login)] = (_clock(), v.price, v.was)
    return problems


# ---------------------------------------------------------------- sessions


def _verified_login(ctx: RouteContext, scoped: Cookies) -> bool:
    """A custom session can accept a preference alone. Check the UK markers too."""
    nonblank = [c for c in scoped if isinstance(c.get("value"), str) and c["value"].strip()]
    return (
        has_login_cookie(nonblank, SITES["amazon"])
        and ctx.sessions is not None
        and ctx.sessions.logged_in(ctx.session, scoped)
    )


@dataclass
class SessionInfo:
    """The cookies sent with the page and the price calls, and why there are none."""

    cookies: Cookies | None = field(default=None, repr=False)
    configured: bool = False
    why: str = ""


async def session_for(ctx: RouteContext) -> SessionInfo:
    """The Amazon session to send, from the session store. Cookies stay in memory."""
    store, name = ctx.sessions, ctx.session
    if store is None or not name or not store.configured(name):
        return SessionInfo(None, False, "no Amazon session on this server")
    try:
        session = await ctx.load_session()
    except SessionError as exc:
        return SessionInfo(None, True, f"session could not be read ({exc})")
    if session is None:
        return SessionInfo(None, True, "session could not be read")
    if session.state != "logged_in":
        return SessionInfo(None, True, session.why or "the saved Amazon login has expired")
    scoped = request_cookies(ctx.url, store.cookies_for(session, ctx.url))
    cookies = [c for c in scoped if SITES["amazon"].keeps_cookie(c["name"], c["domain"])]
    if not cookies:
        return SessionInfo(None, True, "the saved session has no amazon.co.uk cookies")
    if not _verified_login(ctx, cookies):
        return SessionInfo(None, True, "the saved Amazon login has expired")
    return SessionInfo(cookies, True)


def page_login(html: str) -> str | None:
    """LOGGED_IN / LOGGED_OUT from the page's account greeting, or None."""
    found = _GREETING.search(html)
    if not found:
        return None
    text = " ".join(found.group(1).split()).lower()
    return LOGGED_IN if text.startswith("hello, ") and "sign in" not in text else LOGGED_OUT


def scrub_session_page(html: str) -> str:
    """Strip personalised navigation and delivery location before publishing page text."""
    tree = product_facts.parse_html(html)
    if tree is None:
        return ""
    names = tree.xpath('//*[@id="nav-link-accountList-nav-line-1"]')
    name = ""
    if names and page_login(html) == LOGGED_IN:
        name = names[0].text_content().partition(",")[2].strip()
    private_nodes = tree.xpath(
        '//*[@id="navbar" or @id="nav-link-accountList" or @id="nav-link-accountList-nav-line-1"'
        ' or starts-with(@id,"nav-flyout-account") or starts-with(@id,"glow-ingress")'
        ' or starts-with(@id,"contextualIngress") or starts-with(@id,"nav-global-location")]'
    )
    # Match each label separately so an Update location link cannot hide its containing line.
    for label in ("Deliver to ", "Delivering to ", "Update location "):
        private_nodes.extend(
            tree.xpath(
                "//*[self::a or self::div or self::span or self::p]"
                '[starts-with(concat(normalize-space(.)," "),$label) and'
                ' not(descendant::*[starts-with(concat(normalize-space(.)," "),$label)])]',
                label=label,
            )
        )
    for node in private_nodes:
        if node.getparent() is not None:
            node.drop_tree()
    if name:
        private = re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.IGNORECASE)
        for node in tree.xpath("//*[not(self::script or self::style)]"):
            if node.text:
                node.text = private.sub("", node.text)
            if node.tail:
                node.tail = private.sub("", node.tail)
            for attr in ("title", "alt", "aria-label"):
                if attr in node.attrib:
                    node.attrib[attr] = private.sub("", node.attrib[attr])
    return lxml_html.tostring(tree, encoding="unicode")


def session_line(login: str | None, info: SessionInfo | None) -> str:
    """The sheet's first line: whose prices and delivery dates these are."""
    if login == LOGGED_IN:
        return "- **Prices and delivery:** your own, logged in with your Amazon session."
    why = ""
    if info is not None and info.configured:
        why = f" ({info.why or 'the Amazon session was not accepted'})"
    elif info is not None:
        why = f" ({info.why})"
    return (
        f"- **Prices and delivery:** logged out{why}: prices a logged-out shopper sees; "
        "delivery dates are a logged-out shopper's, not Prime dates."
    )


# ---------------------------------------------------------------- Markdown and blocks


def _cell(text: str) -> str:
    return (text or "").replace("|", "/").strip()


def _availability(v: Variant, current: str, page_availability: str) -> str:
    if v.asin == current:
        return page_availability or "selected"
    if v.state == "UNAVAILABLE" or (v.priced and not v.price):
        return "no featured offer"
    if v.price or v.state == "AVAILABLE":
        return "available"
    return ""


def variants_markdown(
    tw: Twister,
    page_availability: str = "",
    problems: list[str] | None = None,
    *,
    inline_only: bool = False,
) -> str:
    """The variants table for a product page."""
    heads = [*tw.labels, "ASIN", "Price", "Availability"]
    rows = ["| " + " | ".join(heads) + " |", "|" + "---|" * len(heads)]
    unpriced = 0
    for v in tw.variants:
        names = list(v.values)
        if v.asin == tw.current and names:
            names[-1] = f"{names[-1]} (this page)"
        if v.price:
            price = v.price + (f" (was {v.was})" if v.was else "")
            if v.offer:
                price = price_label(
                    price, v.offer.offer_type, v.offer.condition, v.offer.condition_note
                )
        elif v.priced:
            price = "no price shown"
        elif inline_only:
            price = "unknown"
        else:
            price = "not loaded"
            unpriced += 1
        avail = _availability(v, tw.current, page_availability)
        rows.append("| " + " | ".join(_cell(x) for x in [*names, v.asin, price, avail]) + " |")
    notes = []
    if unpriced:
        cut = len(tw.variants) > MAX_PRICED
        notes.append(
            f"{unpriced} variant(s) not priced"
            + (f": only the first {MAX_PRICED} are asked for" if cut else "")
            + "."
        )
    for problem in dict.fromkeys(problems or []):
        notes.append(f"Variant prices: {problem}.")
    head = f"## Variants ({len(tw.variants)}, prices from the page's own swatch data)\n\n"
    tail = ("\n\n" + "\n".join(f"- {n}" for n in notes)) if notes else ""
    return head + "\n".join(rows) + tail + "\n"


def variants_block(tw: Twister, page_availability: str = "", currency: str = "GBP") -> Variants:
    rows = []
    for v in tw.variants:
        rows.append(
            VariantRow(
                options=dict(zip(tw.labels, v.values, strict=False)),
                asin=v.asin,
                price=v.offer or product_facts.parse_price(v.price, currency),
                was=product_facts.parse_price(v.was, currency) if v.was else None,
                availability=_availability(v, tw.current, page_availability),
            )
        )
    return Variants(list(tw.labels), rows)


@dataclass
class Sheet:
    markdown: str
    blocks: list[Block]
    warnings: list[str]
    login: str | None
    title: str = ""
    asin: str = ""  # the variant whose facts the page shows


async def sheet(
    html: str,
    url: str,
    page_markdown: str,
    fetcher: SlotFetcher,
    info: SessionInfo | None,
    mask: Callable[[str], str] | None = None,
    *,
    isolated: bool = False,
    greeting: str | None = None,
) -> Sheet | None:
    """Facts, whose-prices line and variants above the page text, or None when the page
    is not a product page (an interstitial, a CAPTCHA)."""
    if greeting is None:
        greeting = page_login(html)
    if mask:
        html = await asyncio.to_thread(mask, html)
    login = greeting if info and info.cookies else LOGGED_OUT
    found = await asyncio.to_thread(product_facts.facts, html, url, signed_in=login == LOGGED_IN)
    tw = await asyncio.to_thread(twister, html)
    swatches_only = tw is None
    if tw is None:
        tw = await asyncio.to_thread(_swatch_twister, html, product_asin(url) or "")
    if tw is None and not found:
        return None
    blocks: list[Block] = []
    warnings: list[str] = []
    facts_block = product_facts.block(found) if found else None
    if facts_block:
        blocks.append(facts_block)
    table = ""
    if tw is not None:
        cookies = info.cookies if info and login == LOGGED_IN else None
        if swatches_only:
            problems = []
        elif info and info.configured and greeting == LOGGED_IN and not cookies:
            problems = ["session unavailable for the price call"]
        else:
            problems = await price_variants(url, tw, fetcher, cookies, login, isolated=isolated)
        if facts_block and (offer := facts_block.price):
            for variant in tw.variants:
                if variant.asin == tw.current and (
                    swatches_only
                    or offer.offer_type in ("used", "amazon_resale")
                    or facts_block.other_price
                ):
                    variant.price = found["Price"]
                    variant.was = ""
                    variant.offer = offer
                    break
        avail = found.get("Availability", "")
        table = variants_markdown(tw, avail, problems, inline_only=swatches_only)
        currency = (product_facts.parse_price(found.get("Price", "")) or Price(0, "GBP")).currency
        blocks.append(variants_block(tw, avail, currency))
        if problems:
            warnings.append("variant prices: " + "; ".join(dict.fromkeys(problems)))
    line = session_line(login, info)
    for block in blocks:
        if isinstance(block, Variants) and warnings and not any(row.price for row in block.rows):
            block.prices = "Variant prices unavailable."
        elif isinstance(block, (ProductFacts, Variants)):
            block.prices = line.removeprefix("- **Prices and delivery:** ")
    head = product_facts.markdown(found, [line]) if found else product_facts.HEAD + line + "\n"
    md = head + ("\n" + table if table else "") + "\n" + page_markdown
    asin = (tw.current if tw else "") or (product_asin(url) or "" if found else "")
    return Sheet(md, blocks, warnings, login, found.get("Title", ""), asin)


def _challenge(reply: EngineReply) -> bool:
    body = reply.raw[: judge.CHALLENGE_SCAN].decode("utf-8", "replace") if reply.raw else reply.html
    return (
        reply.status == "blocked"
        or reply.cloudflare_challenge
        or reply.http_status in (403, 429, 503)
        or "validatecaptcha" in reply.final_url.lower()
        or judge.looks_blocked(body[: judge.CHALLENGE_SCAN], body)
    )


def session_barrier(url: str, reply: EngineReply) -> Literal["challenge", "login required"] | None:
    """A signed-in robot check or sign-in wall, including an unfollowed redirect."""
    target = urlparse(urljoin(url, reply.redirect_to or reply.final_url))
    destination = target.path.casefold()
    body = reply.raw[: judge.CHALLENGE_SCAN].decode("utf-8", "replace") if reply.raw else reply.html
    if (
        reply.cloudflare_challenge
        or "validatecaptcha" in destination
        or re.search(r"<title>\s*[^<]*robot check\b", body, re.I)
        or judge.looks_blocked(body[: judge.CHALLENGE_SCAN], body)
    ):
        return "challenge"
    if (
        target.scheme == "https"
        and _UK_HOST.search(target.hostname or "")
        and (
            destination.rstrip("/") in {"/ap/signin", "/gp/sign-in.html"}
            or re.search(r"<title>\s*[^<]*amazon sign.in\b", body, re.I)
            or re.search(r'<form\b[^>]*(?:/ap/signin|name=["\']signIn["\'])', body, re.I)
        )
    ):
        return "login required"
    return "challenge" if _challenge(reply) else None


def session_blocked(ctx: RouteContext, engine_id: str, *, auth_rejected: bool) -> RouteResult:
    if auth_rejected:
        ctx.reject_session()
    reason = SESSION_BLOCKED if auth_rejected else "Amazon access challenge"
    return RouteResult("final", engine_id, reason=reason, block=True, no_cache=True)


class AmazonRoute:
    name = NAME
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        asin = product_asin(url)
        if asin is None or not uk_product(url):
            return None
        return f"https://www.amazon.co.uk/dp/{asin}"

    @staticmethod
    def _slot_fetcher(ctx: RouteContext) -> SlotFetcher:
        async def fetch(url: str, cookies: Cookies | None) -> EngineReply | None:
            scoped = request_cookies(url, cookies)
            if cookies and not _verified_login(ctx, scoped):
                return None
            reply = await ctx.get(
                url,
                raw=True,
                cookies=scoped or None,
                timeout_s=SLOT_TIMEOUT_S,
                follow_redirects=False,
            )
            barrier = session_barrier(url, reply) if scoped else None
            if barrier or (ctx.opts.stop_on_block and _challenge(reply)):
                raise PriceBlocked(auth_rejected=barrier == "login required")
            return reply

        return fetch

    async def run(self, ctx: RouteContext) -> RouteResult:
        """The product page. When the read lands on /clp without product facts, a session
        asks once for the full page. Only that product page or a real sign-in wall or
        CAPTCHA (block) ends the read there; anything else leaves the page to http."""
        info = await session_for(ctx)
        done, landed = await self._read(ctx, info, ctx.url)
        if not landed or done.status == "ok" or done.block:
            return done
        reason = done.reason
        if info.cookies:
            done, _ = await self._read(
                ctx, info, f"https://www.amazon.co.uk/dp/{product_asin(ctx.url)}{FULL_PAGE}"
            )
            if done.status == "ok":
                return done
            reason = f"{reason}; full page: {done.reason}"
            if done.block:
                return replace(done, reason=reason)
        return RouteResult(
            "failed",
            ctx.fetcher_id,
            reason=reason,
            no_cache=True,
            tried=frozenset() if info.cookies else frozenset({"http"}),
        )

    async def _read(
        self, ctx: RouteContext, info: SessionInfo, url: str
    ) -> tuple[RouteResult, bool]:
        """The result for url, and whether it came from the product's /clp page, which
        is ok only with product facts."""
        landed = False
        try:
            reply = await self._follow(ctx, info, url)
            if isinstance(reply, RouteResult):
                return reply, False
            landed = _asked_page(ctx.url, reply.final_url) and not _same_product(
                ctx.url, reply.final_url
            )
            done = await self._page(ctx, info, url, reply)
        except budget.LimitExceeded:
            if not landed and url == ctx.url:
                raise
            done = RouteResult("failed", ctx.fetcher_id, reason="route resource limit")
        has_facts = any(isinstance(block, ProductFacts) for block in done.blocks)
        if landed and not done.block and not (done.status == "ok" and has_facts):
            why = done.reason or "no product facts"
            done = RouteResult("failed", ctx.fetcher_id, reason=f"/clp page: {why}")
        return done, landed

    async def _follow(
        self, ctx: RouteContext, info: SessionInfo, url: str
    ) -> EngineReply | RouteResult:
        """The page at the end of url's redirects, or the result that ends them early."""
        reply = await ctx.get(
            url, cookies=info.cookies, page=True, follow_redirects=not info.cookies
        )
        hops = 0
        while info.cookies:
            if barrier := session_barrier(reply.final_url or url, reply):
                return session_blocked(
                    ctx, ctx.fetcher_id, auth_rejected=barrier == "login required"
                )
            # A hop may be any Amazon UK address; only the end must be the product.
            # Otherwise the normal chain reads the page instead.
            wrong = ""
            if not reply.redirect_to:
                if not hops or _asked_page(ctx.url, reply.final_url):
                    break
                wrong = _unexpected(reply.final_url)
            else:
                target = urljoin(reply.final_url or url, reply.redirect_to)
                if not _uk_https(target):
                    wrong = _unexpected(target)
                elif hops >= MAX_PRODUCT_HOPS:
                    wrong = f"{_unexpected(target)} (after {hops} redirects)"
            if wrong:
                return RouteResult("failed", ctx.fetcher_id, reason=wrong, no_cache=True)
            hops += 1
            reply = await ctx.get(target, cookies=info.cookies, page=True, follow_redirects=False)
        return reply

    async def _page(
        self, ctx: RouteContext, info: SessionInfo, url: str, reply: EngineReply
    ) -> RouteResult:
        """What the answer to url says about the product."""
        tried = frozenset({"http"})
        if reply.cut_document is not None:
            # The product URL is a document whose transfer ran out. Only this main
            # page fetch counts: a variant slot is another URL.
            return RouteResult(
                "final",
                ctx.fetcher_id,
                reason="document",
                cut_document=reply.cut_document,
            )
        if reply.http_status not in judge.FINAL_STATUSES:
            reason = ""
            location = ""
            destination = reply.redirect_to or reply.final_url
            if extraction.login_redirect(ctx.url, destination):
                reason = "login required"
                location = extraction.login_location(ctx.url, destination)
            elif "<form" in reply.html.casefold():
                try:
                    check = await asyncio.to_thread(
                        budget.run,
                        partial(
                            extraction.inspect_html,
                            reply.html,
                            reply.final_url,
                            extraction.Intent(),
                        ),
                        ctx.timeout_s,
                    )
                except budget.LimitExceeded:
                    return RouteResult("final", ctx.fetcher_id, reason="route evidence limit")
                if check.page.kind == "access_barrier":
                    reason = check.page.reasons[0]
            if reason:
                if info.cookies:
                    return session_blocked(
                        ctx, ctx.fetcher_id, auth_rejected=reason == "login required"
                    )
                return RouteResult(
                    "final", ctx.fetcher_id, reason=reason, block=True, final_url=location
                )
        if ctx.opts.stop_on_block and _challenge(reply):
            return RouteResult(
                "blocked", ctx.fetcher_id, reason="product blocked", block=True, tried=tried
            )
        if not _asked_page(ctx.url, reply.final_url):
            return RouteResult(
                "failed",
                ctx.fetcher_id,
                reason=_unexpected(reply.final_url),
                no_cache=True,
                tried=frozenset() if info.cookies else tried,
            )
        sent_session = bool(info.cookies)
        if info.cookies and not _verified_login(
            ctx, request_cookies(reply.final_url, info.cookies)
        ):
            info = SessionInfo(None, True, "no active login for the product page")
        html = reply.html
        code = reply.http_status
        if reply.status == "not_found":
            return RouteResult(
                "final", ctx.fetcher_id, reason=f"HTTP {code}", final_url=reply.final_url
            )
        if reply.status != "ok" or code != 200 or not html:
            kind = "blocked" if reply.status == "blocked" else "failed"
            return RouteResult(kind, ctx.fetcher_id, reason=f"HTTP {code}", tried=tried)
        if product_shell(ctx.url, html):
            return RouteResult(
                "blocked", ctx.fetcher_id, reason="a page frame without the product", tried=tried
            )
        if judge.looks_blocked(html[: judge.CHALLENGE_SCAN], html):
            return RouteResult(
                "blocked", ctx.fetcher_id, reason="a challenge page", block=True, tried=tried
            )
        greeting = page_login(html) if sent_session else None
        if sent_session:
            html = await asyncio.to_thread(scrub_session_page, html)
        page = await ctx.convert(html, reply.final_url or url) if ctx.convert else None
        page_md = page.markdown if page else ""
        try:
            out = await sheet(
                html,
                ctx.url,
                page_md,
                self._slot_fetcher(ctx),
                info,
                ctx.mask,
                isolated=ctx.opts.stop_on_block,
                greeting=greeting,
            )
        except PriceBlocked as exc:
            if info.cookies:
                return session_blocked(ctx, ctx.fetcher_id, auth_rejected=exc.auth_rejected)
            return RouteResult(
                "blocked", ctx.fetcher_id, reason="prices blocked", block=True, tried=tried
            )
        if out is None:
            # An unavailable product may still have a useful description.
            if not judge.judge(reply, page_md, html, "http", ctx.thresholds).accepted:
                return RouteResult(
                    "failed",
                    ctx.fetcher_id,
                    reason="not a product page",
                    no_cache=sent_session,
                    tried=frozenset() if sent_session else tried,
                )
            out = Sheet(page_md, [], [], greeting if info.cookies else LOGGED_OUT)
        logged_out = info.configured and out.login != LOGGED_IN
        return RouteResult(
            "ok",
            ctx.fetcher_id,
            title=page.title if page else "",
            markdown=out.markdown,
            blocks=[*out.blocks, *page.blocks] if page else out.blocks,
            warnings=[*out.warnings, *page.warnings] if page else out.warnings,
            final_url=reply.final_url or url,
            content_type=reply.content_type,
            # A logged-out sheet while a session is configured is not kept, so the
            # next fetch after a fresh login is not served from the cache.
            no_cache=logged_out,
            cache_variant="session" if out.login == LOGGED_IN else "",
            evidence=extraction.facts(identity=out.title, variant=out.asin),
        )

    async def enrich(self, ctx: RouteContext, html: str, final_url: str) -> RouteResult | None:
        """Facts and variants for a product page another step returned (no session:
        a browser step sends none)."""
        if not _same_product(ctx.url, final_url) or product_shell(ctx.url, html):
            return None
        info = SessionInfo(None, False, "this step sends no session")
        try:
            out = await sheet(html, ctx.url, "", self._slot_fetcher(ctx), info)
        except Exception:  # noqa: BLE001 - never lose a page over its extras
            return None
        if out is None:
            return None
        return RouteResult(
            "ok",
            ctx.fetcher_id,
            markdown=out.markdown,
            blocks=out.blocks,
            warnings=out.warnings,
            evidence=extraction.facts(identity=out.title, variant=out.asin),
        )
