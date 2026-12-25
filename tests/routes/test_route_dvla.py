import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, core, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.paths import resolve
from frankenweb.routes import dvla
from frankenweb.routes.dvla import (
    DvlaAuctionRoute,
    DvlaPlatesRoute,
    auction_total,
    plate_age,
)

_FIXTURES = Path(__file__).with_name("fixtures") / "dvla"
_DVLA = "https://dvlaregistrations.dvla.gov.uk"
_SUPER = f"{_DVLA}/search/results.html?action=index&search=LEX&searched=true&language=en"
_CURRENT = (
    f"{_DVLA}/search/current-number-plates.html?searched=true&language=en&super=LEX"
    "&sort=price&sortdir=asc"
)
_EVENT = "https://dvlaauction.co.uk/Event/Details/B288/January-Timed-Online-Auction"


def _fetch(url: str, fetcher: FakeFetcher) -> dict[str, Any]:
    paths = resolve()
    router = core.Core(
        paths,
        "test",
        core.TokenHolder(),
        None,
        chains=chains.load(paths, use_local=False, env={}, browser_ids={"patchright-stealth"}),
        routes=routes.load(),
        slots={fetcher.id: chains.Slot(fetcher, "free")},
    )
    with TestClient(core.make_app(router, admin=True)) as client:
        response = client.post("/v0/fetch", json={"url": url, "format": "json", "fresh": True})
    assert response.status_code == 200
    return response.json()


def _page(name: str) -> str:
    return (_FIXTURES / f"{name}.html").read_text()


def _dvla_reply(url: str) -> EngineReply:
    start = parse_qs(urlsplit(url).query).get("start", ["0"])[0]
    if urlsplit(url).path == "/search/results.html":
        name = "super-search-lex"
    else:
        name = "current-lex-page2" if start == "20" else "current-lex-page1"
    return EngineReply("ok", 200, url, html=_page(name))


def _blocks(response: dict[str, Any]) -> list[dict[str, Any]]:
    return json.loads(response["blocks"][0])["blocks"]


def _envelope(response: dict[str, Any]) -> dict[str, Any]:
    return json.loads(response["blocks"][0])


@pytest.mark.parametrize(
    ("reg", "style", "earliest"),
    [
        ("AB12 LEX", "current", date(2012, 3, 1)),
        ("AB62LEX", "current", date(2012, 9, 1)),
        ("AU70 LEX", "current", date(2020, 9, 1)),
        ("AA27 LEX", "current", date(2027, 3, 1)),
        ("B30 LEX", "prefix", date(1984, 8, 1)),
        ("T1 ABC", "prefix", date(1999, 3, 1)),
        ("Y999 ABC", "prefix", date(2001, 3, 1)),
        ("ABC 123D", "suffix", date(1966, 1, 1)),
        ("LEX 1F", "suffix", date(1967, 8, 1)),
        ("99 LEX", "dateless", None),
        ("LEX 9", "dateless", None),
        ("ABC 1234", "dateless", None),
        ("HELLO", "unknown", None),
    ],
)
def test_plate_age_by_style(reg: str, style: str, earliest: date | None) -> None:
    age = plate_age(reg)
    assert (age.style, age.earliest) == (style, earliest)


def test_auction_total_adds_vat_premium_and_fee() -> None:
    # 200 + 40 VAT + 6 premium + 1.20 VAT on premium + 80 fee
    assert auction_total(Decimal(200)) == Decimal("327.20")
    assert auction_total(Decimal(1000), Decimal(7)) == Decimal("1364.00")


def test_targets() -> None:
    plates = DvlaPlatesRoute()
    assert plates.target(_SUPER.replace("https", "http")) == _SUPER
    assert plates.target(f"{_DVLA}/search/results.html?search=") is None
    assert plates.target(f"{_DVLA}/buy.html?plate=AB12%20LEX") is None
    assert plates.target("https://example.com/search/results.html?search=LEX") is None
    auction = DvlaAuctionRoute()
    assert auction.target(_EVENT + "/") == _EVENT
    assert auction.target(_EVENT + "?page=3&x=1") == _EVENT + "?page=3"
    assert auction.target(_EVENT + "?page=1") == _EVENT
    assert auction.target("https://www.dvlaauction.co.uk/Event/Details/B289/February") == (
        "https://dvlaauction.co.uk/Event/Details/B289/February"
    )
    assert auction.target("https://dvlaauction.co.uk/Event/LotDetails/B288/151-A") is None


def test_super_search_reads_every_style_with_price_basis() -> None:
    fetcher = FakeFetcher("scrapling-http", reply=_dvla_reply)
    response = _fetch(_SUPER, fetcher)
    envelope = _envelope(response)
    assert envelope["engine"]["step"] == "route:dvla-plates"
    assert envelope["status"] == "ok"
    table, links = envelope["blocks"]
    assert table["columns"][:5] == [
        "Registration",
        "Style",
        "Sale",
        "Price (basis)",
        "Total to pay",
    ]
    rows = {row[0]: row for row in table["rows"]}
    assert len(rows) == 12
    assert rows["AA26 LEX"][1:6] == [
        "current",
        "Buy now",
        "£999 (incl. VAT and the £80 assignment fee)",
        "£999",
        "2026-03-01",
    ]
    assert rows["B30 LEX"][1] == "prefix"
    assert rows["B30 LEX"][5] == "1984-08-01"
    assert rows["H111 LEX"][2] == "Auction"
    assert rows["H111 LEX"][3].startswith("£200 starting price (hammer price only")
    assert rows["H111 LEX"][4] == "£327.20 at the starting price"
    assert rows["H111 LEX"][7].endswith("/auction/howtobuy/plate/H111%20LEX")
    assert rows["LA53 XXY"][2:5] == ["Auction (not yet scheduled)", "", ""]
    hrefs = [item["href"] for item in links["items"]]
    assert any(
        "current-number-plates.html" in href and "super=LEX&sort=plate" in href for href in hrefs
    )
    assert any("auction-plates.html?search=LEX" in href for href in hrefs)


def test_style_page_reads_rows_matches_and_next_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dvla, "_today", lambda: date(2026, 12, 1))
    fetcher = FakeFetcher("scrapling-http", reply=_dvla_reply)
    envelope = _envelope(_fetch(_CURRENT, fetcher))
    assert envelope["status"] == "ok"
    table, links = envelope["blocks"]
    assert len(table["rows"]) == 20
    first = table["rows"][0]
    assert first[:5] == [
        "AY12 LEX",
        "current",
        "Buy now",
        "£250 (incl. VAT and the £80 assignment fee)",
        "£250",
    ]
    assert first[6] == "This registration is only available to buy until 12th December."
    assert links["items"][0]["text"] == "Next page"
    assert links["items"][0]["href"].endswith("&start=20")

    response = _fetch(_CURRENT + "&start=20", FakeFetcher("scrapling-http", reply=_dvla_reply))
    assert "Showing 21-40 of 21,018 matches" in _envelope(response)["markdown"]
    page2 = _envelope(response)["blocks"][0]["rows"]
    assert page2[0][0] == "BB61 LEX"
    # Seen live: 11 of the 20 plates on page 2 were already on page 1 (all at £250).
    assert len({row[0] for row in page2} & {row[0] for row in table["rows"]}) == 11
    assert "a page can repeat plates already shown" in _envelope(response)["markdown"]


def test_no_results_page_is_ok_and_missing_rows_fall_back() -> None:
    empty = '<div id="cdResults"><div class="noresults callout">No results found</div></div>'
    fetcher = FakeFetcher("scrapling-http", reply=EngineReply("ok", 200, _SUPER, html=empty))
    response = _fetch(_SUPER, fetcher)
    assert _envelope(response)["engine"]["step"] == "route:dvla-plates"
    assert "No DVLA results for LEX" in _envelope(response)["markdown"]

    bare = "<html><body><p>Showing super search results for 'LEX'</p></body></html>"
    fetcher = FakeFetcher("scrapling-http", reply=EngineReply("ok", 200, _SUPER, html=bare))
    response = _fetch(_SUPER, fetcher)
    assert "route:dvla-plates" not in json.dumps(_envelope(response)["engine"] or {})


def _lots(rows: list[dict[str, Any]], total: int = 2000) -> bytes:
    # The DataTables reply shape read by the catalogue page script. Values are synthetic.
    return json.dumps(
        {"draw": 1, "recordsTotal": total, "recordsFiltered": total, "data": rows}
    ).encode()


def _auction_reply(lots: bytes) -> Any:
    def reply(url: str) -> EngineReply:
        if "/Event/GetLotsAjax" in url:
            return EngineReply("ok", 200, url, "application/json", raw=lots)
        return EngineReply("ok", 200, url, html=_page("auction-event"))

    return reply


def test_auction_event_reads_details_lots_and_fees() -> None:
    lots = (_FIXTURES / "auction-lots-page1.json").read_bytes()
    fetcher = FakeFetcher("scrapling-http", reply=_auction_reply(lots))
    response = _fetch(_EVENT, fetcher)
    envelope = _envelope(response)
    assert envelope["engine"]["step"] == "route:dvla-auction"
    assert envelope["status"] == "ok"
    assert fetcher.calls[0] == _EVENT
    query = parse_qs(urlsplit(fetcher.calls[1]).query)
    assert query["eventId"] == ["11757651"]
    assert (query["start"], query["length"]) == (["0"], ["50"])
    details, lot_table, links = envelope["blocks"]
    assert dict(map(tuple, details["rows"])) == {
        "Status": "Preview",
        "Starts": "06/01/2027 10:00:00 (UK time)",
        "First Lot Closes": "12/01/2027 11:00:00 (UK time)",
        "Lots": "2,000",
        "Buyer's premium": "3% + VAT",
    }
    assert len(lot_table["rows"]) == 50
    assert lot_table["rows"][0] == [
        "1",
        "151 A",
        "dateless",
        "£2,500",
        "No bids",
        "£3,170 at the starting price",
        "2027-01-12 11:00:00 UK time",
        "Preview",
        "Any date",
        "https://dvlaauction.co.uk/Event/LotDetails/B288/151-A",
    ]
    assert lot_table["rows"][2][1:6] == [
        "A111 AAA",
        "prefix",
        "£200",
        "No bids",
        "£327.20 at the starting price",
    ]
    assert "Lots 1-50 of 2,000, page 1." in _envelope(response)["markdown"]
    assert (
        "hammer price + 20% VAT, 3% buyer's premium + 20% VAT, + £80"
        in _envelope(response)["markdown"]
    )
    assert links["items"][0]["href"] == _EVENT + "?page=2"


def test_auction_lots_use_current_bid_and_skip_withdrawn() -> None:
    lots = _lots(
        [
            {
                "LotNumber": "51",
                "Registration": "AB12 LEX",
                "OriginalPrice": "250",
                "CurrentPrice": "1000",
                "CurrentListingActionId": 77,
                "EndDTTM": "2027-01-12T11:01:00.0000000",
                "Status": "Active",
                "AuctionReference": "B288",
                "Withdrawn": False,
            },
            {"LotNumber": "52", "Registration": "GONE 1", "Withdrawn": True},
        ],
        total=52,
    )
    fetcher = FakeFetcher("scrapling-http", reply=_auction_reply(lots))
    response = _fetch(_EVENT + "?page=2", fetcher)
    assert parse_qs(urlsplit(fetcher.calls[1]).query)["start"] == ["50"]
    blocks = _envelope(response)["blocks"]
    assert len(blocks) == 2
    assert blocks[1]["rows"] == [
        [
            "51",
            "AB12 LEX",
            "current",
            "£250",
            "£1,000",
            "£1,316 at the current bid",
            "2027-01-12 11:01:00 UK time",
            "Active",
            "2012-03-01",
            "https://dvlaauction.co.uk/Event/LotDetails/B288/AB12-LEX",
        ]
    ]
    assert "Lots 51-51 of 52, page 2." in _envelope(response)["markdown"]


def test_auction_event_redirected_off_the_auction_site_fails() -> None:
    def reply(url: str) -> EngineReply:
        return EngineReply(
            "ok", 200, "https://example.com/Event/Details", html=_page("auction-event")
        )

    fetcher = FakeFetcher("scrapling-http", reply=reply)
    response = _fetch(_EVENT, fetcher)
    assert "route:dvla-auction" not in json.dumps(_envelope(response)["engine"] or {})
    assert len(fetcher.calls) >= 1 and not any("GetLotsAjax" in c for c in fetcher.calls)


def test_auction_event_without_lots_is_partial() -> None:
    fetcher = FakeFetcher("scrapling-http", reply=_auction_reply(b"<html>error</html>"))
    response = _fetch(_EVENT, fetcher)
    envelope = _envelope(response)
    assert envelope["engine"]["step"] == "route:dvla-auction"
    assert envelope["status"] == "partial"
    assert "DVLA auction lots did not load" in " ".join(envelope["warnings"])
    assert len(envelope["blocks"]) == 1


def test_a_search_url_without_searched_gets_it() -> None:
    """DVLA answers results.html?search=LEX alone with its empty form ("No results");
    the route adds searched=true (live run 2026-12-25)."""
    plates = DvlaPlatesRoute()
    bare = f"{_DVLA}/search/results.html?search=LEX"
    assert plates.target(bare) == bare + "&searched=true"
    assert plates.target(_SUPER) == _SUPER


def test_auction_page_reads_lots_and_unscheduled_plates() -> None:
    """The auction list puts each plate in a div box, unscheduled ones in a span."""
    url = f"{_DVLA}/search/auction-plates.html?search=LEX&searched=true"
    fetcher = FakeFetcher(
        "scrapling-http",
        reply=lambda u: EngineReply("ok", 200, u, html=_page("auction-plates-lex")),
    )
    envelope = _envelope(_fetch(url, fetcher))
    assert envelope["status"] == "ok"
    table = envelope["blocks"][0]
    rows = {row[0]: row for row in table["rows"]}
    assert len(rows) == 71
    assert rows["LE73 XUS"][2:5] == [
        "Auction",
        "£250 starting price (hammer price only: add 20% VAT, the buyer's premium + VAT "
        "and the £80 fee)",
        "£389 at the starting price",
    ]
    assert rows["H111 LEX"][4] == "£327.20 at the starting price"
    assert rows["LA53 XXY"][2:5] == ["Auction (not yet scheduled)", "", ""]


@pytest.mark.parametrize(
    ("today", "kept"),
    [
        (date(2026, 12, 1), True),
        (date(2026, 12, 12), True),
        (date(2026, 12, 25), False),
        (date(2027, 6, 30), True),
    ],
)
def test_a_buy_until_note_goes_once_its_date_has_passed(today: date, kept: bool) -> None:
    page = dvla._search_rows(_page("current-lex-page1"), today)
    note = "This registration is only available to buy until 12th December."
    assert (page.rows[0][6] == note) is kept
    assert page.rows[0][6] in (note, "")
