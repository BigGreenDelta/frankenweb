"""plate_search: the dealer routes' tables merged by registration, cheapest first."""

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from frankenweb import cache, chains, routes
from frankenweb.core import Core, make_app
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.envelope.types import Table
from frankenweb.mcp.access import AccessKey, verifier
from frankenweb.paths import Paths, resolve
from frankenweb.routes import plates
from frankenweb.routes.base import Need, RouteContext, RouteResult
from frankenweb.secrets import TokenHolder

_FIXTURES = Path(__file__).with_name("fixtures") / "plates"
_PAGES = {
    "www.plates4less.co.uk": "plates4less-lex.html",
    "www.nationalnumbers.co.uk": "national-numbers-lex.html",
    "absolutereg.co.uk": "absolute-reg-lex.html",
    "www.carreg.co.uk": "carreg-lex.html",
}
HEAD = {"accept": "application/json, text/event-stream", "authorization": "Bearer synthetic"}
VERSION = "2026-07-28"


def pounds(cell: str) -> float:
    return float(cell.split()[0].lstrip("£").replace(",", ""))


def dealer_reply(url: str) -> EngineReply:
    for host, name in _PAGES.items():
        if f"//{host}/" in url:
            return EngineReply("ok", 200, url, html=(_FIXTURES / name).read_text())
    return EngineReply("failed", 599, url)


class FakeDvlaRoute:
    """Stands in for the DVLA route until it lands: one table, other column names."""

    name = "dvla-plates"
    needs: frozenset[Need] = frozenset({"fetcher"})

    def target(self, url: str) -> str | None:
        return url if url.startswith("https://dvlaregistrations.dvla.gov.uk/search/") else None

    async def run(self, ctx: RouteContext) -> RouteResult:
        table = Table(
            "DVLA plates",
            ["Registration", "Price incl. VAT and GBP 80 fee", "Fits from"],
            [["AU70 LEX", "£999.00", ""], ["ZZ70 LEX", "£399.00", ""]],
        )
        return RouteResult("ok", ctx.fetcher_id, "DVLA plates", "DVLA plates", [table])


def make_router(paths: Paths, *, dvla: bool, reply: Any = dealer_reply) -> Core:
    sites = chains.load(resolve(), use_local=False, env={}).sites
    loaded = routes.load()
    if dvla:
        sites = (chains.Site("dvlaregistrations.dvla.gov.uk/search/*", route="dvla-plates"), *sites)
        loaded["dvla-plates"] = FakeDvlaRoute()
    else:
        sites = tuple(s for s in sites if s.route != "dvla-plates")
        loaded.pop("dvla-plates", None)
    read = FakeFetcher("http", reply=reply)
    return Core(
        paths,
        "test",
        TokenHolder(),
        None,
        [read],
        chains=replace(chains.http_only(["http"], min_chars=0), sites=sites),
        routes=loaded,
        slots={"http": chains.Slot(read, "free")},
    )


@pytest.fixture(params=[False, True], ids=["dealers", "with-dvla"])
def web(request: pytest.FixtureRequest, paths: Paths) -> Iterator[tuple[TestClient, bool]]:
    router = make_router(paths, dvla=request.param)
    app = make_app(router, False, bearer=AccessKey(verifier(b"synthetic")))
    with TestClient(app, base_url="http://localhost", headers=HEAD) as client:
        yield client, request.param


def call(web: TestClient, **args: Any) -> dict:
    params = dict(
        name="plate_search",
        arguments=args,
        _meta={
            "io.modelcontextprotocol/protocolVersion": VERSION,
            "io.modelcontextprotocol/clientInfo": {"name": "reader", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        },
    )
    headers = {
        "mcp-protocol-version": VERSION,
        "mcp-method": "tools/call",
        "mcp-name": "plate_search",
    }
    r = web.post(
        "/mcp", headers=headers, json=dict(jsonrpc="2.0", id=2, method="tools/call", params=params)
    )
    lines = [
        json.loads(x[5:]) for x in r.text.splitlines() if x.startswith("data:") and x[5:].strip()
    ]
    return (lines or [r.json()])[-1]["result"]


def test_plate_search_merges_dealers_cheapest_first(web: tuple[TestClient, bool]) -> None:
    client, dvla = web
    result = call(client, term="lex", format="json")
    assert not result.get("isError")
    env = json.loads(result["content"][0]["text"])
    assert env["status"] == "ok" and env["title"] == "Plates for LEX"
    (table,) = env["blocks"]
    assert table["columns"] == plates.MERGED_COLUMNS
    rows = {r[0]: dict(zip(table["columns"], r, strict=True)) for r in table["rows"]}
    # Every row holds the term; near matches such as L70 EXB are left out.
    assert all("LEX" in r.replace(" ", "") for r in rows)
    assert "L70 EXB" not in rows
    assert {r["Match"] for r in rows.values()} == {plates.EXACT}
    c30 = rows["C30 LEX"]
    assert c30["Cheapest total incl. VAT + GBP 80"] == "£776.00"
    assert c30["Cheapest at"] == "Plates4Less" and c30["Spread"] == "£23.00"
    assert "CarReg £553.00 (basis not stated)" in c30["Offers"]
    assert "National Numbers £799.00" in c30["Offers"]
    # Comparable totals first, cheapest first; then CarReg's basis-unknown prices, also
    # cheapest first; plates on enquiry last.
    cells = [r[2] for r in table["rows"]]
    tiers = [0 if c and "(" not in c else 1 if c else 2 for c in cells]
    assert tiers == sorted(tiers) and 1 in tiers and 0 in tiers
    for tier in (0, 1):
        amounts = [pounds(c) for c, t in zip(cells, tiers, strict=True) if t == tier]
        assert amounts == sorted(amounts)
    # In the Offers cell comparable totals come before the marked basis-unknown price.
    assert c30["Offers"].index("National Numbers") < c30["Offers"].index("CarReg")
    md = env["markdown"]
    assert "Totals include VAT and the GBP 80 DVLA assignment fee" in md
    assert "- Plates4Less: 57 plates" in md and "- CarReg: 28 plates" in md
    if dvla:
        au70 = rows["AU70 LEX"]
        assert (au70["Cheapest total incl. VAT + GBP 80"], au70["Cheapest at"]) == (
            "£999.00",
            "DVLA",
        )
        assert au70["Spread"] == "£1,239.80" and "Plates4Less £2,238.80" in au70["Offers"]
        assert rows["ZZ70 LEX"]["Offers"] == "DVLA £399.00"
        # The all-styles page, then the first page of the current and prefix lists; the
        # same plate on two of them counts once.
        assert "- DVLA: 2 plates" in md
    else:
        assert "- DVLA:" not in md
        assert rows["AU70 LEX"]["Cheapest at"] == "Plates4Less"


def test_plate_search_limits_sources_and_says_when_dvla_is_missing(
    web: tuple[TestClient, bool],
) -> None:
    client, dvla = web
    result = call(client, term="LEX", sources=["dvla", "carreg"], format="json")
    env = json.loads(result["content"][0]["text"])
    assert "- CarReg: 28 plates" in env["markdown"]
    assert "Plates4Less" not in env["markdown"]
    assert ("DVLA plate route not available yet" in env["warnings"]) is not dvla


@pytest.mark.parametrize(
    "args", [dict(term="LE X!"), dict(term="ABCDEFGHI"), dict(term="LEX", sources=["ebay"])]
)
def test_plate_search_rejects_bad_input(web: tuple[TestClient, bool], args: dict) -> None:
    result = call(web[0], format="json", **args)
    assert result["isError"]


# Rows in the shape of the DVLA search route's table (Sale and Total to pay columns).
DVLA_COLUMNS = [
    "Registration",
    "Style",
    "Sale",
    "Price (basis)",
    "Total to pay",
    "Fits vehicles first registered on or after",
    "Notes",
    "Link",
]
DVLA_ROWS = [
    ["AU70 LEX", "current", "Buy now", "£999.00 (incl. VAT and £80 fee)", "£999.00", "", "", ""],
    [
        "LEX 1",
        "dateless",
        "Auction",
        "£250.00 starting price (hammer price)",
        "£327.20 at the starting price",
        "",
        "",
        "",
    ],
    ["LEX 2", "dateless", "Auction (not yet scheduled)", "", "", "", "", ""],
    ["C30 LEX", "suffix", "Auction", "", "£100.00", "", "", ""],
]


def test_auction_lots_stay_out_of_the_comparable_totals() -> None:
    found = plates.offers("DVLA", Table("DVLA", DVLA_COLUMNS, DVLA_ROWS))
    found += [
        ("C30 LEX", plates.Offer("CarReg", None, plates.Decimal(553), "", "", "", "")),
        ("C30 LEX", plates.Offer("Plates4Less", plates.Decimal(776), None, "", "", "", "")),
        ("LEX 1", plates.Offer("CarReg", None, plates.Decimal(900), "", "", "", "")),
    ]
    table, _ = plates.merge("LEX", found)
    rows = {r[0]: dict(zip(table.columns, r, strict=True)) for r in table.rows}
    assert [r[0] for r in table.rows] == ["C30 LEX", "AU70 LEX", "LEX 1", "LEX 2"]
    c30 = rows["C30 LEX"]
    # The auction's £100 stays out of the cheapest total, the spread and the rank.
    assert (c30["Cheapest total incl. VAT + GBP 80"], c30["Cheapest at"]) == (
        "£776.00",
        "Plates4Less",
    )
    assert c30["Spread"] == ""
    assert c30["Offers"] == (
        "Plates4Less £776.00; CarReg £553.00 (basis not stated); DVLA auction, from £100.00"
    )
    lex1 = rows["LEX 1"]
    assert lex1["Cheapest total incl. VAT + GBP 80"] == "£900.00 (basis not stated)"
    assert lex1["Offers"] == "CarReg £900.00 (basis not stated); DVLA auction, from £327.20"
    lex2 = rows["LEX 2"]
    assert (lex2["Cheapest total incl. VAT + GBP 80"], lex2["Cheapest at"]) == (
        "auction, not yet priced",
        "DVLA",
    )


def test_trailing_text_in_a_total_marks_a_lower_bound() -> None:
    table = Table("t", ["Registration", "Total"], [["LEX 9", "£410.00 at the current bid"]])
    ((_, offer),) = plates.offers("DVLA", table)
    assert offer.auction and offer.text() == "DVLA auction, from £410.00"


def test_a_failed_source_makes_the_answer_partial_and_uncached(paths: Paths) -> None:
    def reply(url: str) -> EngineReply:
        return EngineReply("failed", 599, url) if "carreg" in url else dealer_reply(url)

    router = make_router(paths, dvla=False, reply=reply)
    assert router.chains is not None
    router.cache = cache.Cache(paths.cache, router.chains)
    app = make_app(router, False, bearer=AccessKey(verifier(b"synthetic")))
    with TestClient(app, base_url="http://localhost", headers=HEAD) as client:
        for _ in range(2):
            env = json.loads(call(client, term="LEX", format="json")["content"][0]["text"])
            assert env["status"] == "partial"
            assert not env.get("cached_at") and not env.get("from_cache")
            assert "- CarReg: no plate table" in env["markdown"]
            assert "- Plates4Less: 57 plates" in env["markdown"]
        router.cache.close()


def test_plate_search_asks_three_dvla_pages() -> None:
    urls = plates.search_urls(plates.DVLA, "LEX")
    assert [u.split("?")[0].rsplit("/", 1)[1] for u in urls] == [
        "results.html",
        "current-number-plates.html",
        "prefix-number-plates.html",
    ]
    assert all("searched=true" in u for u in urls)
    assert all("sort=plate" in u for u in urls[1:])
    assert plates.search_urls("carreg", "LEX") == ["https://www.carreg.co.uk/reg-search/lex"]


@pytest.mark.parametrize(
    ("registration", "term", "match"),
    [
        ("C30 LEX", "LEX", plates.EXACT),
        ("LE57 XUS", "LEXUS", plates.ACROSS_AGE),
        ("LE73 XUS", "L3XUS", plates.ACROSS_AGE),
        ("T4 KUM1", "TAKUMI", plates.PLATESPEAK),
        ("L3 XUS", "LEXUS", plates.PLATESPEAK),
        ("8IG 80B", "BIGBOB", plates.PLATESPEAK),
        ("L70 EXB", "LEX", ""),
        ("BL53 XUS", "LEXUS", ""),
        ("L300 XUS", "LEXUS", ""),
        ("L1 XUS", "LEXUS", ""),
        # Across the age digits the term starts at a word edge and covers at least
        # half the plate letters, so short terms in the middle do not count.
        ("AE12 XYZ", "EX", ""),
        ("AA12 BCD", "AB", ""),
        ("AL12 EXY", "LEX", ""),
        ("AL12 EXY", "ALEX", plates.ACROSS_AGE),
        ("LE12 XYZ", "LEX", plates.ACROSS_AGE),
        # A digit term read in the last three letters alone stays platespeak.
        ("AB12 CAR", "C4R", plates.PLATESPEAK),
    ],
)
def test_a_plate_reads_as_the_term_exactly_across_the_age_or_in_platespeak(
    registration: str, term: str, match: str
) -> None:
    assert plates.reads_as(registration, term) == match


def test_merge_keeps_split_and_platespeak_reads() -> None:
    offer = plates.Offer("National Numbers", plates.Decimal(1089), None, "", "", "", "")
    found = [(reg, offer) for reg in ("LE57 XUS", "L3 XUS", "BL53 XUS", "LEXUS 1")]
    table, dropped = plates.merge("LEXUS", found)
    assert {r[0]: r[1] for r in table.rows} == {
        "LE57 XUS": plates.ACROSS_AGE,
        "L3 XUS": plates.PLATESPEAK,
        "LEXUS 1": plates.EXACT,
    }
    assert dropped == 1


def test_exact_reads_come_first_then_the_age_split_then_platespeak() -> None:
    def offer(total: int) -> plates.Offer:
        return plates.Offer("Plates4Less", plates.Decimal(total), None, "", "", "", "")

    found = [("AS13 XUS", offer(272)), ("LE57 XUS", offer(1049)), ("LEXUS 1", offer(5000))]
    table, _ = plates.merge("LEXUS", found)
    assert [r[0] for r in table.rows] == ["LEXUS 1", "LE57 XUS", "AS13 XUS"]


class HalfDvlaRoute(FakeDvlaRoute):
    """The DVLA route with its current-plates page failing."""

    async def run(self, ctx: RouteContext) -> RouteResult:
        if "current-number-plates" in ctx.url:
            return RouteResult("failed", ctx.fetcher_id, reason="HTTP 502")
        return await super().run(ctx)


def test_a_failed_dvla_page_is_named_beside_the_plates(paths: Paths) -> None:
    router = make_router(paths, dvla=True)
    router.routes["dvla-plates"] = HalfDvlaRoute()
    app = make_app(router, False, bearer=AccessKey(verifier(b"synthetic")))
    with TestClient(app, base_url="http://localhost", headers=HEAD) as client:
        env = json.loads(call(client, term="LEX", format="json")["content"][0]["text"])
    assert env["status"] == "partial"
    # The route fails (502), the chain falls back to the fetcher, which also fails (599):
    # the route's own failure is the one named.
    assert "- DVLA: 2 plates; current plates page failed: HTTP 502\n" in env["markdown"]
    assert "- Plates4Less: 57 plates\n" in env["markdown"]
