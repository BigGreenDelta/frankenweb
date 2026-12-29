"""Read UK number plate dealer search pages as one plate table each.

Four dealers render their search results in the page itself, so one plain GET
through the http engine is enough:

- Plates4Less   /search/all/<term>/
- National Numbers   /search?search_key=<term> (its /initials-number-plates/<term>
  pages exist only for some short terms and answer 404 for the rest)
- Absolute Reg   /search?term=<term> (results sit in a JSON script in the page)
- CarReg   /reg-search/<term>

Every table has the same columns (COLUMNS). Each price states its basis, because
the dealers do not agree: some show a price before VAT and the GBP 80 DVLA
assignment fee next to a total with both, others one price with no basis at all.
plate_search (mcp.tools) reads these tables and merges them by registration.
"""

import asyncio
import json
import re
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from lxml import html
from lxml.html import HtmlElement

from ..envelope.render import block_markdown
from ..envelope.types import Table
from ..extraction import entries, facts
from ..judge import looks_blocked
from ..plates import SWAPS
from .base import Need, RouteContext, RouteResult

COLUMNS = [
    "Registration",
    "Price",
    "Price basis",
    "Total incl. VAT + GBP 80",
    "Style",
    "Stock",
    "Status",
    "Vehicles after",
    "Link",
]
EX_VAT_AND_FEE = "excl. VAT and GBP 80 fee"
NOT_STATED = "basis not stated"
FEE = Decimal(80)

_TERM = re.compile(r"[A-Za-z0-9]{1,8}")
_MONEY = re.compile(r"£\s*([\d,]+(?:\.\d{1,2})?)")


@dataclass
class Plate:
    registration: str
    price: Decimal | None = None
    basis: str = ""
    total: Decimal | None = None
    style: str = ""
    stock: str = ""
    status: str = ""
    vehicles_after: str = ""
    link: str = ""

    def row(self) -> list[str]:
        return [
            self.registration,
            money(self.price),
            self.basis if self.price is not None else "",
            money(self.total),
            self.style or style_of(self.registration),
            self.stock,
            self.status,
            self.vehicles_after,
            self.link,
        ]


def money(value: Decimal | None) -> str:
    return "" if value is None else f"£{value:,.2f}"


def parse_money(text: str) -> Decimal | None:
    found = _MONEY.search(text)
    if not found:
        return None
    try:
        return Decimal(found[1].replace(",", ""))
    except InvalidOperation:
        return None


def style_of(registration: str) -> str:
    """The style a registration's layout shows: current, prefix or suffix."""
    for style, layout in (
        ("Current", r"[A-Z]{2}\d{2} ?[A-Z]{3}"),
        ("Prefix", r"[A-HJ-NPR-Y]\d{1,3} ?[A-Z]{3}"),
        ("Suffix", r"[A-Z]{3} ?\d{1,3}[A-HJ-NPR-Y]"),
    ):
        if re.fullmatch(layout, registration.upper()):
            return style
    return ""


def compact(registration: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", registration.upper())


def _text(node: HtmlElement) -> str:
    return " ".join(node.text_content().split())


def _first(node: HtmlElement, selector: str) -> str:
    found = node.cssselect(selector)
    return _text(found[0]) if found else ""


def _style(label: str) -> str:
    for style in ("Current", "Prefix", "Suffix", "Dateless", "Cherished", "Irish"):
        if style.lower() in label.lower():
            return style
    return ""


# ---------------------------------------------------------------- parsers


def _p4l_label(group: HtmlElement) -> str:
    """The group's style label, such as "Pre-owned Suffix plates"."""
    label = group.cssselect(".searchSection div div")
    return " ".join((label[0].text or "").split()).rstrip(":") if label else ""


def plates4less(source: str, base: str) -> tuple[list[Plate], list[str]]:
    doc = html.fromstring(source)
    plates: dict[str, Plate] = {}
    grouped = [
        (group, item)
        for group in doc.cssselect("section[data-result-group]")
        for item in group.cssselect("article.searchResultItem")
    ]
    # Featured plates sit outside the style groups; a grouped copy says more.
    featured = [(None, item) for item in doc.cssselect("article.searchResultItem")]
    for group, item in grouped + featured:
        reg = _first(item, ".p4l__plate")
        link = item.cssselect("a[href]")
        if not reg or compact(reg) in plates:
            continue
        label = _p4l_label(group) if group is not None else ""
        after = ""
        if (age := item.cssselect(".p4l__age-filter-message")) and (
            m := re.search(r"\d{2}/\d{2}/\d{4}", _text(age[0]))
        ):
            after = "" if m[0].endswith("/1900") else m[0]
        plates[compact(reg)] = Plate(
            reg,
            parse_money(_first(item, ".p4l__price-base")),
            EX_VAT_AND_FEE,
            parse_money(_first(item, ".p4l__price-with-fees")),
            _style(label),
            ("Pre-owned" if label.startswith("Pre-owned") else "Unissued") if label else "",
            _first(item, "span.text-primary, span.text-success"),
            after,
            urljoin(base, link[0].get("href", "")) if link else "",
        )
    warnings = []
    for group in doc.cssselect("section[data-result-group]"):
        count = int(group.get("data-result-group-count") or 0)
        shown = len(group.cssselect("article.searchResultItem"))
        if count > shown:
            label = _p4l_label(group)
            warnings.append(f"Plates4Less showed {shown} of {count} {label} (first page only)")
    return list(plates.values()), warnings


def national_numbers(source: str, base: str) -> tuple[list[Plate], list[str]]:
    doc = html.fromstring(source)
    plates: dict[str, Plate] = {}
    for anchor in doc.cssselect("a.number_plate[data-plate]"):
        item = next(anchor.iterancestors("li"), None)
        reg = " ".join((anchor.get("data-plate") or "").split())
        if item is None or not reg or compact(reg) in plates:
            continue
        total = parse_money(_first(item, ".inc_fees"))
        price = parse_money(_first(item, ".ex_fees"))
        kind = item.cssselect(".type")
        style = " ".join((kind[0].text or "").split()) if kind else ""
        plates[compact(reg)] = Plate(
            reg,
            price,
            'site\'s "ex. VAT & DVLA fee" price',
            total,
            _style(style) or style,
            "",
            "Buy now" if item.cssselect("a.buy") else "Enquire for price",
            "",
            urljoin(base, anchor.get("href", "")),
        )
    warnings = []
    if (m := re.search(r"\b([\d,]+) Plates\b", _text(doc))) and (
        count := int(m[1].replace(",", ""))
    ) > len(plates):
        warnings.append(f"National Numbers showed {len(plates)} of {count} plates (this page only)")
    return list(plates.values()), warnings


_AR_TYPES = {1: "Current", 2: "Prefix", 3: "Suffix", 4: "Dateless", 5: "Irish"}
_AR_ORIGIN = "https://absolutereg.co.uk"


def _decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def absolute_reg(source: str, base: str) -> tuple[list[Plate], list[str]]:
    scripts = html.fromstring(source).cssselect("script#initial-results")
    if not scripts:
        return [], []
    try:
        data = json.loads(scripts[0].text or "")
    except ValueError, RecursionError:
        return [], []
    if not isinstance(data, dict):
        return [], []
    found: list[tuple[str, dict]] = []
    results = data.get("results")
    for group, patterns in results.items() if isinstance(results, dict) else []:
        for items in patterns.values() if isinstance(patterns, dict) else []:
            found.extend((group, item) for item in items if isinstance(item, dict))
    best = data.get("best_matches")
    if isinstance(best, list):
        found.extend(("", item) for item in best if isinstance(item, dict))
    plates: dict[str, Plate] = {}
    for group, item in found:
        reg = item.get("registration")
        if not isinstance(reg, str) or not reg.strip() or compact(reg) in plates:
            continue
        slug = item["slug"] if isinstance(item.get("slug"), str) else reg
        plates[compact(reg)] = Plate(
            " ".join(reg.split()),
            _decimal(item.get("price")),
            EX_VAT_AND_FEE,
            _decimal(item.get("total_plate")),
            _AR_TYPES.get(item.get("type"), "") if isinstance(item.get("type"), int) else "",
            {"preowned": "Pre-owned", "current": "Unissued"}.get(group, ""),
            "",
            "",
            f"{_AR_ORIGIN}/registration/{quote(compact(slug))}",
        )
    warnings = []
    totals = data.get("totals")
    for group, patterns in totals.items() if isinstance(totals, dict) else []:
        count = sum(v for v in patterns.values() if isinstance(v, int) and not isinstance(v, bool))
        shown = sum(1 for g, _ in found if g == group)
        if count > shown:
            warnings.append(f"Absolute Reg showed {shown} of {count} {group} plates")
    return list(plates.values()), warnings


def carreg(source: str, base: str) -> tuple[list[Plate], list[str]]:
    doc = html.fromstring(source)
    plates: dict[str, Plate] = {}
    warnings = []
    for header in doc.cssselect(".results-header"):
        label = _first(header, "h2")
        listing = header.getnext()
        if listing is None or "plates" not in (listing.get("class") or "").split():
            continue
        tip = header.cssselect(".tooltip")
        stock = "Unissued" if tip and "un-issued" in (tip[0].get("title") or "").lower() else ""
        items = listing.cssselect("li")
        for item in items:
            reg = _first(item, "b")
            if not reg or compact(reg) in plates:
                continue
            link = item.cssselect("a[href]")
            price = parse_money(_first(item, "strong"))
            plates[compact(reg)] = Plate(
                reg,
                price,
                NOT_STATED,
                None,
                _style(label),
                stock,
                "",
                "",
                urljoin(base, link[0].get("href", "")) if link else "",
            )
        if more := re.search(r"([\d,]+) more", _first(header, ".right")):
            warnings.append(f"CarReg showed {len(items)} {label}, {more[1]} more not read")
    return list(plates.values()), warnings


# ---------------------------------------------------------------- routes


def _term(value: str) -> str | None:
    return value.upper() if _TERM.fullmatch(value) else None


class _PlateRoute:
    name = ""
    label = ""
    host = ""
    needs: frozenset[Need] = frozenset({"fetcher"})

    def search_url(self, term: str) -> str:
        raise NotImplementedError

    def term_of(self, url: str) -> str | None:
        raise NotImplementedError

    def parse(self, source: str, base: str) -> tuple[list[Plate], list[str]]:
        raise NotImplementedError

    def target(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.hostname not in (
            self.host,
            "www." + self.host.removeprefix("www."),
            self.host.removeprefix("www."),
        ):
            return None
        term = self.term_of(url)
        return self.search_url(term) if term else None

    async def run(self, ctx: RouteContext) -> RouteResult:
        reply = await ctx.get(ctx.url, page=True)
        engine = ctx.fetcher_id
        if reply.status == "blocked" or reply.cloudflare_challenge:
            status = f" (HTTP {reply.http_status})" if reply.http_status else ""
            return RouteResult("blocked", engine, reason=f"{self.label} blocked the search{status}")
        if reply.status != "ok" or not reply.html:
            status = f" (HTTP {reply.http_status})" if reply.http_status else ""
            return RouteResult("failed", engine, reason=f"{self.label} search unavailable{status}")
        source = ctx.mask(reply.html) if ctx.mask else reply.html
        plates, warnings = await asyncio.to_thread(self.parse, source, reply.final_url or ctx.url)
        if not plates:
            if looks_blocked("", source):
                return RouteResult("blocked", engine, reason=f"{self.label} challenge page")
            return RouteResult("failed", engine, reason=f"{self.label} showed no plates")
        term = self.term_of(ctx.url) or ""
        title = f"{self.label} plates for {term}"
        table = Table(title, COLUMNS, [p.row() for p in plates])
        note = (
            f"{len(plates)} plates from {self.label}. Price basis per row; the total adds "
            "VAT and the GBP 80 DVLA assignment fee where the dealer shows it."
        )
        return RouteResult(
            "ok",
            engine,
            title=title,
            markdown=note + "\n\n" + block_markdown(asdict(table)),
            blocks=[table],
            warnings=warnings,
            final_url=reply.final_url or ctx.url,
            evidence=facts(entries=entries((p.registration, p.link) for p in plates)),
        )


class Plates4LessRoute(_PlateRoute):
    name = "plates4less-search"
    label = "Plates4Less"
    host = "www.plates4less.co.uk"

    def search_url(self, term: str) -> str:
        return f"https://{self.host}/search/all/{term}"

    def term_of(self, url: str) -> str | None:
        m = re.fullmatch(r"/search/all/([^/]+)/?", urlsplit(url).path)
        return _term(m[1]) if m else None

    def parse(self, source: str, base: str) -> tuple[list[Plate], list[str]]:
        return plates4less(source, base)


class NationalNumbersRoute(_PlateRoute):
    name = "national-numbers-search"
    label = "National Numbers"
    host = "www.nationalnumbers.co.uk"

    def search_url(self, term: str) -> str:
        return f"https://{self.host}/search?search_key={term}"

    def term_of(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.path.rstrip("/") == "/search":
            values = parse_qs(parts.query).get("search_key", [])
            return (
                _term(values[0]) if len(values) == 1 and len(parse_qs(parts.query)) == 1 else None
            )
        m = re.fullmatch(r"/initials-number-plates/([^/]+)/?", parts.path)
        return _term(m[1]) if m and not parts.query else None

    def parse(self, source: str, base: str) -> tuple[list[Plate], list[str]]:
        return national_numbers(source, base)


class AbsoluteRegRoute(_PlateRoute):
    name = "absolute-reg-search"
    label = "Absolute Reg"
    host = "absolutereg.co.uk"

    def search_url(self, term: str) -> str:
        return f"https://{self.host}/search?term={term}&type=super"

    def term_of(self, url: str) -> str | None:
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        key = {"/search": "term", "/number-plate-search": "search"}.get(parts.path.rstrip("/"))
        values = query.get(key, []) if key else []
        return _term(values[0]) if len(values) == 1 else None

    def parse(self, source: str, base: str) -> tuple[list[Plate], list[str]]:
        return absolute_reg(source, base)


class CarRegRoute(_PlateRoute):
    name = "carreg-search"
    label = "CarReg"
    host = "www.carreg.co.uk"

    def search_url(self, term: str) -> str:
        return f"https://{self.host}/reg-search/{term.lower()}"

    def term_of(self, url: str) -> str | None:
        parts = urlsplit(url)
        m = re.fullmatch(r"/reg-search/([^/]+)/?", parts.path)
        return _term(m[1]) if m and not parts.query else None

    def parse(self, source: str, base: str) -> tuple[list[Plate], list[str]]:
        return carreg(source, base)


DEALERS: dict[str, _PlateRoute] = {
    "plates4less": Plates4LessRoute(),
    "national-numbers": NationalNumbersRoute(),
    "absolute-reg": AbsoluteRegRoute(),
    "carreg": CarRegRoute(),
}

# ---------------------------------------------------------------- merged search

# The DVLA route joins plate_search once a site rule routes these URLs. The all-styles
# page shows only a few plates per style (12 for LEX), so the first page of the current
# and prefix lists joins it, in plate order (price order repeats plates across pages).
_DVLA_ORIGIN = "https://dvlaregistrations.dvla.gov.uk"
# Each page as (the name a failure is reported against, its search URL).
DVLA_SEARCHES = (
    (
        "all styles page",
        _DVLA_ORIGIN + "/search/results.html?search={term}&action=index&searched=true&language=en",
    ),
    (
        "current plates page",
        _DVLA_ORIGIN + "/search/current-number-plates.html"
        "?searched=true&language=en&super={term}&sort=plate&sortdir=asc",
    ),
    (
        "prefix plates page",
        _DVLA_ORIGIN + "/search/prefix-number-plates.html"
        "?searched=true&language=en&super={term}&sort=plate&sortdir=asc",
    ),
)
DVLA = "dvla"
SOURCES = (DVLA, *DEALERS)
MERGED_COLUMNS = [
    "Registration",
    "Match",
    "Cheapest total incl. VAT + GBP 80",
    "Cheapest at",
    "Spread",
    "Offers",
    "Style",
    "Vehicles after",
    "Link",
]


def search_term(value: str) -> str | None:
    return _term(value.strip().replace(" ", ""))


def search_urls(source: str, term: str) -> list[str]:
    if source == DVLA:
        return [url.format(term=term) for _, url in DVLA_SEARCHES]
    return [DEALERS[source].search_url(term)]


def page_name(source: str, index: int) -> str:
    """The search page a failure is reported against: DVLA asks three."""
    return DVLA_SEARCHES[index][0] if source == DVLA else "search page"


def search_url(source: str, term: str) -> str:
    return search_urls(source, term)[0]


# ---------------------------------------------------------------- reading a plate as a word

# Digits that read as letters on a plate (platespeak), as in plate_ideas.
_DIGIT_LETTERS: dict[str, tuple[str, ...]] = {}
for _digits, _letter, _ in SWAPS:
    _DIGIT_LETTERS[_digits] = (*_DIGIT_LETTERS.get(_digits, ()), _letter)
_CURRENT_LAYOUT = re.compile(r"([A-Z]{2})\d{2}([A-Z]{3})")


def _letter_readings(text: str) -> set[str]:
    """text with each digit (or digit pair such as 13 = B) kept or read as a letter."""
    found: set[str] = set()

    def walk(i: int, out: str) -> None:
        if len(found) > 4096:
            return
        if i == len(text):
            found.add(out)
            return
        walk(i + 1, out + text[i])
        for digits, letters in _DIGIT_LETTERS.items():
            if text.startswith(digits, i):
                for letter in letters:
                    walk(i + len(digits), out + letter)

    walk(0, "")
    return found


EXACT = "exact"
ACROSS_AGE = "across the age digits"
PLATESPEAK = "platespeak"
MATCHES = (EXACT, ACROSS_AGE, PLATESPEAK)


def _reads_from_edge(letters: str, word: str) -> bool:
    """A word read in a current plate's five letters once the age digits are skipped. It
    starts at the first letter and covers at least half the letters, so AE12 XYZ does
    not read EX. A word in the last three letters alone does not cross the age digits:
    C4R on AB12 CAR reads as platespeak."""
    return 2 * len(word) >= len(letters) and letters.startswith(word)


def reads_as(registration: str, term: str) -> str:
    """How a registration reads as the term: exact (holds it), across the age digits
    (LE57 XUS reads LEXUS once the age identifier is skipped), platespeak (T4 KUM1
    reads TAKUMI), or "" when it does not read as the term at all."""
    key, want = compact(registration), compact(term)
    if not want:
        return ""
    if want in key:
        return EXACT
    wanted = _letter_readings(want)
    if m := _CURRENT_LAYOUT.fullmatch(key):
        if any(_reads_from_edge(r, w) for r in _letter_readings(m[1] + m[2]) for w in wanted):
            return ACROSS_AGE
    if any(w in r for r in _letter_readings(key) for w in wanted):
        return PLATESPEAK
    return ""


def label(source: str) -> str:
    return "DVLA" if source == DVLA else DEALERS[source].label


@dataclass
class Offer:
    source: str
    total: Decimal | None
    price: Decimal | None
    basis: str
    style: str
    vehicles_after: str
    link: str
    # An auction lot: the total at the starting price or current bid, a lower bound on
    # what the hammer price costs, so it never ranks against fixed totals.
    auction: bool = False

    def tier(self) -> int:
        """0 comparable total, 1 price with an unknown basis, 2 auction, 3 no price."""
        if self.auction:
            return 2 if self.amount() is not None else 3
        if self.total is not None:
            return 0
        return 1 if self.price is not None else 3

    def amount(self) -> Decimal | None:
        return self.total if self.total is not None else self.price

    def cheapest(self) -> str:
        amount = self.amount()
        match self.tier():
            case 0:
                return money(amount)
            case 1:
                return f"{money(amount)} ({self.basis or NOT_STATED})"
            case 2:
                return f"auction, from {money(amount)}"
        return "auction, not yet priced" if self.auction else ""

    def text(self) -> str:
        return f"{self.source} {self.cheapest() or 'price on enquiry'}"


def _column(columns: list[str], *words: str, avoid: str = "") -> int | None:
    for i, name in enumerate(columns):
        low = name.lower()
        if all(w in low for w in words) and not (avoid and avoid in low):
            return i
    return None


def offers(source: str, table: Table) -> list[tuple[str, Offer]]:
    """(registration, offer) pairs from a plate table. Reads COLUMNS, and by name any
    table with a registration and a price column (the DVLA route's)."""
    cols = table.columns
    reg = _column(cols, "reg")
    total = _column(cols, "total")
    if total is None:
        total = _column(cols, "price", "incl")
    price = _column(cols, "price", avoid="basis")
    if price == total:
        price = None
    basis = _column(cols, "basis")
    style = _column(cols, "style")
    after = _column(cols, "after")
    link = _column(cols, "link")
    sale = _column(cols, "sale")
    if reg is None or (total is None and price is None):
        return []

    def cell(row: list[str], i: int | None) -> str:
        return row[i] if i is not None and i < len(row) else ""

    found = []
    for row in table.rows:
        registration = " ".join(cell(row, reg).upper().split())
        if not compact(registration):
            continue
        total_text = cell(row, total)
        # "£327.20 at the starting price": trailing words mean the total is not final.
        auction = "auction" in cell(row, sale).lower() or bool(
            _MONEY.sub("", total_text, count=1).strip(" .") and parse_money(total_text)
        )
        found.append(
            (
                registration,
                Offer(
                    source,
                    parse_money(cell(row, total)),
                    parse_money(cell(row, price)),
                    cell(row, basis),
                    cell(row, style),
                    cell(row, after),
                    cell(row, link),
                    auction,
                ),
            )
        )
    return found


def merge(term: str, found: list[tuple[str, Offer]]) -> tuple[Table, int]:
    """One row per registration that reads as the term (reads_as), exact reads first and
    each group cheapest first, and
    the number of lookalike registrations left out (dealers add near matches such as
    L70 EXB)."""
    plates: dict[str, tuple[str, list[Offer]]] = {}
    matches: dict[str, str] = {}
    dropped: set[str] = set()
    for registration, offer in found:
        key = compact(registration)
        if key not in matches:
            matches[key] = reads_as(registration, term)
        if not matches[key]:
            dropped.add(key)
            continue
        _, listed = plates.setdefault(key, (registration, []))
        if all(o.source != offer.source for o in listed):
            listed.append(offer)

    def order(o: Offer) -> tuple[int, Decimal]:
        return (o.tier(), o.amount() or Decimal(0))

    rows: list[tuple[tuple[int, int, Decimal], list[str]]] = []
    for registration, listed in plates.values():
        # Comparable totals first, then prices with an unknown basis, then auction
        # lower bounds, then plates on enquiry.
        listed.sort(key=order)
        best = listed[0] if listed[0].tier() < 3 or listed[0].auction else None
        totals = [o.total for o in listed if o.tier() == 0 and o.total is not None]
        spread = money(max(totals) - min(totals)) if len(totals) > 1 else ""
        amount = best.cheapest() if best else ""
        style = next((o.style for o in listed if o.style), "") or style_of(registration)
        after = next((o.vehicles_after for o in listed if o.vehicles_after), "")
        # Exact reads first, then reads across the age digits, then platespeak; each
        # group cheapest first.
        rank = order(best) if best else (3, Decimal(0))
        rows.append(
            (
                (MATCHES.index(matches[compact(registration)]), *rank),
                [
                    registration,
                    matches[compact(registration)],
                    amount,
                    best.source if best else "",
                    spread,
                    "; ".join(o.text() for o in listed),
                    style,
                    after,
                    best.link if best else next((o.link for o in listed if o.link), ""),
                ],
            )
        )
    rows.sort(key=lambda pair: pair[0])
    return Table(f"Plates for {term}", MERGED_COLUMNS, [r for _, r in rows]), len(
        dropped - set(plates)
    )
