"""DVLA Personalised Registrations search pages and the DVLA timed auction catalogue.

dvlaregistrations.dvla.gov.uk renders its search results in the page HTML, but the
generic main-content step keeps only the "Showing super search results" line. This
route reads the result rows itself:

- /search/results.html?search=TERM: all styles, a few plates per style plus auction lots
- /search/current-number-plates.html?super=TERM: current style (AB12 CDE), 20 per page
- /search/prefix-number-plates.html?super=TERM: prefix style (A123 BCD), 20 per page
- /search/auction-plates.html?search=TERM and /search/results-dateless-plates.html

Paging is the site's own `start` offset (0, 20, 40 ...). DVLA lists at most 1,000.

dvlaauction.co.uk (DVLA timed online auctions, run by John Pye) shows each auction's
lots through a JSON call. The route reads the event page for its dates and premium,
then the lots, 50 per page (`?page=N`, the site's own parameter).

Every price says what it includes. DVLA fixed prices include VAT and the 80 pound
assignment fee. An auction price is the hammer price only; the buyer also pays 20%
VAT on it, a buyer's premium (3% at the time of writing) plus VAT, and the 80 pound
assignment fee.
"""

import json
import re
from dataclasses import asdict, dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

from lxml import html

from ..envelope.render import block_markdown
from ..envelope.types import Block, LinkItem, Links, Table
from ..extraction import entries, facts
from ..judge import looks_blocked
from .base import Need, RouteContext, RouteResult

_DVLA = "dvlaregistrations.dvla.gov.uk"
_DVLA_ORIGIN = f"https://{_DVLA}"
_SEARCH_PATHS = {
    "/search/results.html": "all styles",
    "/search/current-number-plates.html": "current style",
    "/search/prefix-number-plates.html": "prefix style",
    "/search/auction-plates.html": "auction",
    "/search/results-dateless-plates.html": "dateless",
}
# Query keys that carry a search term on the search pages.
_TERM_KEYS = ("search", "super", "prefix", "prefix1", "prefix2", "numbers", "letter1")
_PAGE_SIZE = 20
_MAX_LISTED = 1000

_AUCTION = "dvlaauction.co.uk"
_AUCTION_ORIGIN = f"https://{_AUCTION}"
_EVENT_PATH = re.compile(r"/Event/Details/([A-Za-z0-9]+)/[^/]+/?")
_EVENT_ID = re.compile(r"DownloadExcel\?EventID=([0-9]+)")
_LOTS_PER_PAGE = 50

ASSIGNMENT_FEE = Decimal(80)
VAT = Decimal("0.2")
DEFAULT_PREMIUM_PCT = Decimal(3)

FIXED_BASIS = "incl. VAT and the £80 assignment fee"
HAMMER_BASIS = "hammer price only: add 20% VAT, the buyer's premium + VAT and the £80 fee"

_MONEY = re.compile(r"£\s*([0-9][0-9,]*(?:\.[0-9]{2})?)")
_PREMIUM = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%\s*Buyer'?s Premium", re.I)
_LOT_COUNT = re.compile(r"#\s*of\s*Lots:\s*([0-9,]+)", re.I)

# Age identifiers. A plate may not make a vehicle look newer than it is, so a
# dated plate fits vehicles first registered on or after the date its letter or
# number came into use. Dateless plates fit any vehicle.
_PREFIX_DATES = {
    "A": date(1983, 8, 1),
    "B": date(1984, 8, 1),
    "C": date(1985, 8, 1),
    "D": date(1986, 8, 1),
    "E": date(1987, 8, 1),
    "F": date(1988, 8, 1),
    "G": date(1989, 8, 1),
    "H": date(1990, 8, 1),
    "J": date(1991, 8, 1),
    "K": date(1992, 8, 1),
    "L": date(1993, 8, 1),
    "M": date(1994, 8, 1),
    "N": date(1995, 8, 1),
    "P": date(1996, 8, 1),
    "R": date(1997, 8, 1),
    "S": date(1998, 8, 1),
    "T": date(1999, 3, 1),
    "V": date(1999, 9, 1),
    "W": date(2000, 3, 1),
    "X": date(2000, 9, 1),
    "Y": date(2001, 3, 1),
}
_SUFFIX_DATES = {
    "A": date(1963, 1, 1),
    "B": date(1964, 1, 1),
    "C": date(1965, 1, 1),
    "D": date(1966, 1, 1),
    "E": date(1967, 1, 1),
    "F": date(1967, 8, 1),
    "G": date(1968, 8, 1),
    "H": date(1969, 8, 1),
    "J": date(1970, 8, 1),
    "K": date(1971, 8, 1),
    "L": date(1972, 8, 1),
    "M": date(1973, 8, 1),
    "N": date(1974, 8, 1),
    "P": date(1975, 8, 1),
    "R": date(1976, 8, 1),
    "S": date(1977, 8, 1),
    "T": date(1978, 8, 1),
    "V": date(1979, 8, 1),
    "W": date(1980, 8, 1),
    "X": date(1981, 8, 1),
    "Y": date(1982, 8, 1),
}
_CURRENT = re.compile(r"[A-Z]{2}([0-9]{2})[A-Z]{3}")
_PREFIX = re.compile(r"([A-Z])[0-9]{1,3}[A-Z]{3}")
_SUFFIX = re.compile(r"[A-Z]{3}[0-9]{1,3}([A-Z])")
_DATELESS = re.compile(r"[A-Z]{1,3}[0-9]{1,4}|[0-9]{1,4}[A-Z]{1,3}")


@dataclass(frozen=True)
class PlateAge:
    style: str  # current, prefix, suffix, dateless or unknown
    earliest: date | None  # first registration date a vehicle needs; None: any date


def plate_age(registration: str) -> PlateAge:
    """The style of a UK registration and the earliest vehicle date it fits."""
    reg = "".join(registration.upper().split())
    if match := _CURRENT.fullmatch(reg):
        number = int(match[1])
        if number == 0:
            return PlateAge("current", date(2050, 3, 1))
        if number == 50:
            return PlateAge("current", date(2050, 9, 1))
        if number < 50:
            return PlateAge("current", date(2000 + number, 3, 1))
        return PlateAge("current", date(1950 + number, 9, 1))
    if (match := _PREFIX.fullmatch(reg)) and match[1] in _PREFIX_DATES:
        return PlateAge("prefix", _PREFIX_DATES[match[1]])
    if (match := _SUFFIX.fullmatch(reg)) and match[1] in _SUFFIX_DATES:
        return PlateAge("suffix", _SUFFIX_DATES[match[1]])
    if _DATELESS.fullmatch(reg):
        return PlateAge("dateless", None)
    return PlateAge("unknown", None)


def fits_text(age: PlateAge) -> str:
    if age.earliest is not None:
        return age.earliest.isoformat()
    return "Any date" if age.style == "dateless" else ""


def _pounds(value: Decimal) -> str:
    value = value.quantize(Decimal("0.01"), ROUND_HALF_UP)
    if value == value.to_integral_value():
        return f"£{value:,.0f}"
    return f"£{value:,.2f}"


def auction_total(hammer: Decimal, premium_pct: Decimal = DEFAULT_PREMIUM_PCT) -> Decimal:
    """What a buyer pays for a lot at a hammer price: hammer + 20% VAT, the buyer's
    premium + 20% VAT, and the 80 pound DVLA assignment fee."""
    premium = hammer * premium_pct / 100
    total = hammer * (1 + VAT) + premium * (1 + VAT) + ASSIGNMENT_FEE
    return total.quantize(Decimal("0.01"), ROUND_HALF_UP)


def _amount(text: str) -> Decimal | None:
    match = _MONEY.search(text)
    return Decimal(match[1].replace(",", "")) if match else None


def _text(node: Any) -> str:
    return " ".join(node.text_content().split()) if node is not None else ""


# ---------------------------------------------------------------- DVLA search


def _search_target(url: str) -> str | None:
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    if (
        parts.scheme in {"http", "https"}
        and parts.netloc.lower() == _DVLA
        and parts.path in _SEARCH_PATHS
        and any(value.strip() for key in _TERM_KEYS for value in query.get(key, []))
    ):
        # Without searched=true DVLA answers with its empty search form ("No results").
        extra = "" if "searched" in query else ("&" if parts.query else "") + "searched=true"
        return urlunsplit(("https", _DVLA, parts.path, parts.query + extra, ""))
    return None


def _term(url: str) -> str:
    query = parse_qs(urlsplit(url).query)
    for key in ("super", "search"):
        for value in query.get(key, []):
            if value.strip():
                return value.strip().upper()
    return ""


def _sort(url: str) -> str:
    return (parse_qs(urlsplit(url).query).get("sort") or [""])[0]


@dataclass
class _SearchPage:
    rows: list[list[str]]
    matches: int | None
    next_url: str
    no_results: bool
    has_results_area: bool


def _plate_text(link: Any) -> str:
    # The link holds the plate, then a screen-reader span ("Buy now") and maybe a clock.
    parts = [link.text or ""]
    parts += [child.tail or "" for child in link]
    return " ".join(" ".join(parts).split()).upper()


def _has_class(name: str) -> str:
    return f'contains(concat(" ", normalize-space(@class), " "), " {name} ")'


_UNTIL = re.compile(
    r"\buntil (\d{1,2})(?:st|nd|rd|th)? (January|February|March|April|May|June|July|"
    r"August|September|October|November|December)\b",
    re.I,
)
_MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]


def _stale(note: str, today: date) -> bool:
    """A note such as "only available to buy until 12th December" whose date has passed.
    DVLA leaves it on every row after the date (seen on 25 December), and it names no
    year: a date up to half a year back counts as past, a later one as next year's."""
    match = _UNTIL.search(note)
    if not match:
        return False
    try:
        until = date(today.year, _MONTHS.index(match[2].lower()) + 1, int(match[1]))
    except ValueError:
        return False
    return 0 < (today - until).days <= 183


def _today() -> date:
    return date.today()


def _search_rows(source: str, today: date | None = None) -> _SearchPage:
    today = today or _today()
    if not source.strip():
        return _SearchPage([], None, "", False, False)
    tree = html.fromstring(source)
    rows: list[list[str]] = []
    seen: set[str] = set()
    # Each result is a "resultsstrip" box (an li on the search lists, a div on the
    # auction page) holding the plate (a link, or a span for unscheduled lots).
    for link in tree.xpath(f"//*[{_has_class('resultsstripplate')}]"):
        boxes = link.xpath(f"ancestor::*[{_has_class('resultsstrip')}][1]")
        if not boxes:
            continue
        item = boxes[0]
        plate = _plate_text(link) or (link.get("data-plate") or "").upper()
        if not plate or plate in seen:
            continue
        seen.add(plate)
        prices = item.xpath('.//p[contains(@class, "resultsstripprice")]')
        price_node = prices[0] if prices else None
        price_class = price_node.get("class", "") if price_node is not None else ""
        amount = _amount(_text(price_node))
        href = link.get("href") or ""
        if href.startswith("/"):
            href = _DVLA_ORIGIN + quote(href, safe="/?=&")
        elif not href.startswith("http"):
            href = ""
        notes = " ".join(
            note
            for node in item.xpath('.//span[contains(@class, "tooltip_clock message")]')
            if (note := _text(node)) and not _stale(note, today)
        )
        if "not-included-yet" in price_class or "not yet included" in _text(price_node).lower():
            sale, price, total = "Auction (not yet scheduled)", "", ""
        elif "reserveprice" in price_class or "/auction/" in href:
            sale = "Auction"
            price = f"{_pounds(amount)} starting price ({HAMMER_BASIS})" if amount else ""
            total = f"{_pounds(auction_total(amount))} at the starting price" if amount else ""
        else:
            sale = "Buy now"
            price = f"{_pounds(amount)} ({FIXED_BASIS})" if amount else ""
            total = _pounds(amount) if amount else ""
        age = plate_age(plate)
        rows.append([plate, age.style, sale, price, total, fits_text(age), notes, href])
    matches = None
    for name in ("currentmatches", "prefixmatches"):
        values = tree.xpath(f'//input[@name="{name}"]/@value')
        numbers = [int(value) for value in values if value.strip().isdigit()]
        if numbers:
            matches = numbers[0]
            break
    next_links = tree.xpath('//li[contains(@class, "pagination-next")]/a/@href')
    next_url = _DVLA_ORIGIN + next_links[0] if next_links and next_links[0].startswith("/") else ""
    return _SearchPage(
        rows,
        matches,
        next_url,
        bool(tree.xpath('//*[contains(@class, "noresults")]')),
        bool(tree.xpath('//*[@id="cdResults"]')),
    )


def _style_links(term: str) -> list[LinkItem]:
    def page(path: str) -> str:
        query = {"searched": "true", "language": "en", "super": term}
        # Price order is not stable among equal prices, so pages repeat plates.
        query |= {"sort": "plate", "sortdir": "asc"}
        return f"{_DVLA_ORIGIN}{path}?{urlencode(query)}"

    auction = urlencode({"search": term, "searched": "true"})
    return [
        LinkItem(
            "More current style plates (AB12 CDE)", page("/search/current-number-plates.html")
        ),
        LinkItem("More prefix style plates (A123 BCD)", page("/search/prefix-number-plates.html")),
        LinkItem(
            "More plates in DVLA auctions", f"{_DVLA_ORIGIN}/search/auction-plates.html?{auction}"
        ),
    ]


class DvlaPlatesRoute:
    name = "dvla-plates"
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        return _search_target(url)

    async def run(self, ctx: RouteContext) -> RouteResult:
        reply = await ctx.get(ctx.url, page=True)
        engine = ctx.fetcher_id
        if reply.status == "blocked" or reply.cloudflare_challenge or looks_blocked("", reply.html):
            return RouteResult("blocked", engine, reason="DVLA search access blocked")
        if reply.status != "ok" or urlsplit(reply.final_url).netloc.lower() != _DVLA:
            return RouteResult("failed", engine, reason="DVLA search page unavailable")
        source = ctx.mask(reply.html) if ctx.mask else reply.html
        page = _search_rows(source)
        path = urlsplit(ctx.url).path
        term = _term(ctx.url)
        title = f"DVLA personalised registrations: {term or 'search'} ({_SEARCH_PATHS[path]})"
        blocks: list[Block] = []
        lines: list[str] = []
        warnings: list[str] = []
        if page.rows:
            offset = (parse_qs(urlsplit(ctx.url).query).get("start") or ["0"])[0]
            start = int(offset) if offset.isdigit() else 0
            if page.matches is not None:
                last = start + len(page.rows)
                listed = min(page.matches, _MAX_LISTED)
                lines.append(
                    f"Showing {start + 1}-{last} of {page.matches:,} matches "
                    f"(DVLA lists the first {listed:,}, {_PAGE_SIZE} per page)."
                )
                if last < listed:
                    warnings.append(
                        f"DVLA showed {start + 1}-{last} of {page.matches:,} "
                        f"{_SEARCH_PATHS[path]} matches (this page only)"
                    )
            if _sort(ctx.url) == "price" and (page.next_url or start):
                lines.append(
                    "Paging note: with sort=price, DVLA does not keep plates of the same "
                    "price in a fixed order from page to page, so a page can repeat plates "
                    "already shown on another and leave others out. Repeats are not removed "
                    "across pages. Use sort=plate to page through every match."
                )
            lines.append(
                "Buy now prices include VAT and the £80 assignment fee. Auction prices are "
                "hammer prices; the total adds 20% VAT, a 3% buyer's premium + VAT and £80. "
                "Fits: the earliest first registration date of a vehicle the plate may go on."
            )
            table = Table(
                title,
                [
                    "Registration",
                    "Style",
                    "Sale",
                    "Price (basis)",
                    "Total to pay",
                    "Fits vehicles first registered on or after",
                    "Notes",
                    "Link",
                ],
                page.rows,
            )
            blocks.append(table)
        elif page.no_results:
            lines.append(f"No DVLA results for {term or 'this search'}.")
        else:
            return RouteResult("failed", engine, reason="DVLA search results missing")
        links = []
        if page.next_url:
            links.append(LinkItem("Next page", page.next_url))
        if path == "/search/results.html" and term:
            links += _style_links(term)
        if links:
            blocks.append(Links(links))
        markdown = "\n\n".join([*lines, *(block_markdown(asdict(block)) for block in blocks)])
        return RouteResult(
            "ok",
            engine,
            title=title,
            markdown=markdown,
            blocks=blocks,
            warnings=warnings,
            final_url=reply.final_url,
            evidence=facts(
                entries=entries((row[0], row[7]) for row in page.rows),
                total=page.matches,
                next_page=page.next_url,
            ),
        )


# ---------------------------------------------------------------- DVLA auctions


def _event_target(url: str) -> str | None:
    parts = urlsplit(url)
    if (
        parts.scheme in {"http", "https"}
        and parts.netloc.lower() in {_AUCTION, f"www.{_AUCTION}"}
        and _EVENT_PATH.fullmatch(parts.path)
    ):
        page = (parse_qs(parts.query).get("page") or [""])[0]
        query = urlencode({"page": page}) if page.isdigit() and int(page) > 1 else ""
        return urlunsplit(("https", _AUCTION, parts.path.rstrip("/"), query, ""))
    return None


@dataclass
class _Event:
    title: str
    event_id: str
    facts: list[list[str]]
    premium_pct: Decimal
    lot_count: int | None


def _event(source: str) -> _Event:
    tree = html.fromstring(source) if source.strip() else None
    if tree is None:
        return _Event("", "", [], DEFAULT_PREMIUM_PCT, None)
    titles = tree.xpath('//h1[contains(@class, "event-title")]')
    title = ""
    if titles:
        heading = titles[0]
        title = " ".join((heading.text or "").split())
        status = (
            _text(heading.find_class("eventDetails__status")[0])
            if heading.find_class("eventDetails__status")
            else ""
        )
    else:
        status = ""
    match = _EVENT_ID.search(source)
    facts: list[list[str]] = []
    if status:
        facts.append(["Status", status])
    premium = DEFAULT_PREMIUM_PCT
    lot_count = None
    for card in tree.find_class("data-card"):
        label = _text(card.find("strong")) if card.find("strong") is not None else ""
        text = _text(card)
        if label in {"Starts", "First Lot Closes"}:
            value = text.removeprefix(label).strip()
            if found := _LOT_COUNT.search(value):
                lot_count = int(found[1].replace(",", ""))
                value = value[: value.find("(")].strip()
            facts.append([label, f"{value} (UK time)"])
        elif found := _PREMIUM.search(text):
            premium = Decimal(found[1])
    if lot_count is not None:
        facts.append(["Lots", f"{lot_count:,}"])
    facts.append(["Buyer's premium", f"{premium.normalize()}% + VAT"])
    return _Event(title, match[1] if match else "", facts, premium, lot_count)


def _lots_url(event_id: str, page: int) -> str:
    columns = ["LotNumber", "Title", "OriginalPrice", "CurrentPrice"]
    query: list[tuple[str, str]] = [("draw", "1")]
    for index, column in enumerate(columns):
        query += [
            (f"columns[{index}][data]", column),
            (f"columns[{index}][name]", column),
            (f"columns[{index}][searchable]", "true"),
            (f"columns[{index}][orderable]", "true"),
            (f"columns[{index}][search][value]", ""),
            (f"columns[{index}][search][regex]", "false"),
        ]
    query += [
        ("order[0][column]", "0"),
        ("order[0][dir]", "asc"),
        ("start", str((page - 1) * _LOTS_PER_PAGE)),
        ("length", str(_LOTS_PER_PAGE)),
        ("search[value]", ""),
        ("search[regex]", "false"),
        ("eventId", event_id),
        ("breadcrumbs", ""),
        ("showWatchlistOnly", "false"),
        ("statusFilter", ""),
        ("literalTitleMatchOnly", "false"),
    ]
    return f"{_AUCTION_ORIGIN}/Event/GetLotsAjax?{urlencode(query)}"


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() else None


def _end_time(value: Any) -> str:
    # 2027-01-12T11:00:00.0000000, UK time: shown as 2027-01-12 11:00:00 UK time.
    text = str(value or "").split(".")[0].replace("T", " ")
    return f"{text} UK time" if text else ""


def _lot_rows(payload: Any, premium: Decimal) -> tuple[list[list[str]], int | None]:
    if not isinstance(payload, dict):
        return [], None
    data = payload.get("data")
    total = payload.get("recordsTotal")
    rows: list[list[str]] = []
    for lot in data if isinstance(data, list) else []:
        if not isinstance(lot, dict) or lot.get("Withdrawn"):
            continue
        reg = " ".join(str(lot.get("Registration") or lot.get("Title") or "").split()).upper()
        if not reg:
            continue
        start = _decimal(lot.get("OriginalPrice"))
        current = _decimal(lot.get("CurrentPrice"))
        has_bids = bool(lot.get("CurrentListingActionId"))
        bid = current if has_bids and current else None
        basis = bid or start
        total_text = ""
        if basis:
            total_text = f"{_pounds(auction_total(basis, premium))} at the " + (
                "current bid" if bid else "starting price"
            )
        ref = str(lot.get("AuctionReference") or "")
        link = f"{_AUCTION_ORIGIN}/Event/LotDetails/{ref}/{reg.replace(' ', '-')}" if ref else ""
        age = plate_age(reg)
        rows.append(
            [
                str(lot.get("LotNumber") or ""),
                reg,
                age.style,
                _pounds(start) if start else "",
                _pounds(bid) if bid else "No bids",
                total_text,
                _end_time(lot.get("EndDTTM")),
                str(lot.get("Status") or ""),
                fits_text(age),
                link,
            ]
        )
    return rows, total if isinstance(total, int) else None


class DvlaAuctionRoute:
    name = "dvla-auction"
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        return _event_target(url)

    async def run(self, ctx: RouteContext) -> RouteResult:
        engine = ctx.fetcher_id
        parts = urlsplit(ctx.url)
        page = int((parse_qs(parts.query).get("page") or ["1"])[0])
        event_url = urlunsplit(parts._replace(query=""))
        reply = await ctx.get(event_url, page=True)
        if reply.status == "blocked" or reply.cloudflare_challenge or looks_blocked("", reply.html):
            return RouteResult("blocked", engine, reason="DVLA auction access blocked")
        final_host = urlsplit(reply.final_url).netloc.lower()
        if reply.status != "ok" or final_host not in {_AUCTION, f"www.{_AUCTION}"}:
            return RouteResult("failed", engine, reason="DVLA auction page unavailable")
        source = ctx.mask(reply.html) if ctx.mask else reply.html
        event = _event(source)
        if not event.title and not event.event_id:
            return RouteResult("failed", engine, reason="DVLA auction details missing")
        title = f"DVLA auction: {event.title or 'catalogue'}"
        warnings: list[str] = []
        rows: list[list[str]] = []
        next_url = ""
        total: int | None = None
        if event.event_id:
            lots = await ctx.get(
                _lots_url(event.event_id, page),
                raw=True,
                follow_redirects=False,
                headers={
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": event_url,
                },
            )
            if lots.status == "ok" and lots.raw:
                try:
                    rows, total = _lot_rows(json.loads(lots.raw), event.premium_pct)
                except ValueError, RecursionError:
                    rows = []
        if not rows:
            warnings.append("DVLA auction lots did not load")
        premium = f"{event.premium_pct.normalize()}%"
        lines = [
            f"Fees: hammer price + 20% VAT, {premium} buyer's premium + 20% VAT, "
            "+ £80 DVLA assignment fee. Starting price and current bid are hammer prices; "
            "Total to pay applies the fees to the current bid, or to the starting price "
            "when there are no bids."
        ]
        blocks: list[Block] = [Table(f"{title}: details", ["Item", "Value"], event.facts)]
        if rows:
            first = (page - 1) * _LOTS_PER_PAGE + 1
            count = f" of {total:,}" if total is not None else ""
            lines.append(f"Lots {first}-{first + len(rows) - 1}{count}, page {page}.")
            blocks.append(
                Table(
                    f"{title}: lots",
                    [
                        "Lot",
                        "Registration",
                        "Style",
                        "Starting price (hammer)",
                        "Current bid (hammer)",
                        "Total to pay (incl. VAT, premium + VAT, £80 fee)",
                        "Ends",
                        "Status",
                        "Fits vehicles first registered on or after",
                        "Link",
                    ],
                    rows,
                )
            )
            if total is None or page * _LOTS_PER_PAGE < total:
                next_url = f"{event_url}?{urlencode({'page': page + 1})}"
                blocks.append(Links([LinkItem("Next page", next_url)]))
        markdown = "\n\n".join([*lines, *(block_markdown(asdict(block)) for block in blocks)])
        return RouteResult(
            "partial" if warnings else "ok",
            engine,
            title=title,
            markdown=markdown,
            blocks=blocks,
            warnings=warnings,
            final_url=reply.final_url,
            no_cache=bool(warnings),
            evidence=facts(
                identity=event.title,
                entries=entries((row[1], row[-1]) for row in rows) if rows else None,
                total=total if rows else None,
                next_page=next_url,
            ),
        )
