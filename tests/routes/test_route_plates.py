"""UK number plate dealer routes: one plain GET, one plate table with stated price basis."""

import asyncio
from pathlib import Path

import pytest

from frankenweb import chains, routes
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeFetcher
from frankenweb.envelope.types import Table
from frankenweb.paths import resolve
from frankenweb.routes import plates
from frankenweb.routes.base import RouteContext

_FIXTURES = Path(__file__).with_name("fixtures") / "plates"

CASES = {
    "plates4less": (
        "https://www.plates4less.co.uk/search/all/LEX/",
        "https://www.plates4less.co.uk/search/all/LEX",
        "plates4less-lex.html",
    ),
    "national-numbers": (
        "https://www.nationalnumbers.co.uk/initials-number-plates/LEX",
        "https://www.nationalnumbers.co.uk/search?search_key=LEX",
        "national-numbers-lex.html",
    ),
    "absolute-reg": (
        "https://absolutereg.co.uk/number-plate-search?search=lex",
        "https://absolutereg.co.uk/search?term=LEX&type=super",
        "absolute-reg-lex.html",
    ),
    "carreg": (
        "https://www.carreg.co.uk/reg-search/LEX/",
        "https://www.carreg.co.uk/reg-search/lex",
        "carreg-lex.html",
    ),
}


def run(dealer: str, reply: EngineReply | None = None) -> tuple[plates.RouteResult, FakeFetcher]:
    route = plates.DEALERS[dealer]
    url, target, fixture = CASES[dealer]
    assert route.target(url) == target
    if reply is None:
        reply = EngineReply("ok", 200, target, html=(_FIXTURES / fixture).read_text())
    fetcher = FakeFetcher("http", reply=reply)
    ctx = RouteContext(target, 5.0, chains.RequestOpts(), fetcher=fetcher, fetcher_id="http")
    return asyncio.run(route.run(ctx)), fetcher


def rows(result: plates.RouteResult) -> dict[str, dict[str, str]]:
    (table,) = result.blocks
    assert isinstance(table, Table)
    assert table.columns == plates.COLUMNS
    return {r[0]: dict(zip(table.columns, r, strict=True)) for r in table.rows}


def test_routes_are_registered_with_site_rules() -> None:
    config = chains.load(resolve(), use_local=False, env={})
    for route in plates.DEALERS.values():
        assert routes.ROUTES[route.name] is type(route)
        target = route.search_url("LEX")
        site = config.site_for(target)
        assert site is not None and site.route == route.name


@pytest.mark.parametrize(
    "url",
    [
        "https://www.plates4less.co.uk/search/all/LEX/extra",
        "https://www.plates4less.co.uk/search/all/LE%20X/",
        "https://www.nationalnumbers.co.uk/initials-number-plates/lex?page=2",
        "https://www.nationalnumbers.co.uk/search?search_key=LEX&page=2",
        "https://www.nationalnumbers.co.uk/search?search_key=LEX&search_key=ABC",
        "https://absolutereg.co.uk/search?term=LEX&term=ABC",
        "https://absolutereg.co.uk/registration/HH06LEX",
        "https://www.carreg.co.uk/reg-search/toolongterm",
        "https://evil.example/search/all/LEX/",
    ],
)
def test_other_urls_are_left_to_the_chain(url: str) -> None:
    assert all(route.target(url) is None for route in plates.DEALERS.values())


def test_plates4less_reads_both_prices_stock_and_age_date() -> None:
    result, fetcher = run("plates4less")
    assert result.status == "ok" and fetcher.calls == [CASES["plates4less"][1]]
    found = rows(result)
    assert len(found) == 57
    assert found["AU70 LEX"] | {"Link": ""} == {
        "Registration": "AU70 LEX",
        "Price": "£1,799.00",
        "Price basis": plates.EX_VAT_AND_FEE,
        "Total incl. VAT + GBP 80": "£2,238.80",
        "Style": "Current",
        "Stock": "",
        "Status": "AVAILABLE NOW",
        "Vehicles after": "01/09/2020",
        "Link": "",
    }
    assert found["AU70 LEX"]["Link"] == "https://www.plates4less.co.uk/private-number-plate/AU70LEX"
    assert found["99 LEX"]["Stock"] == "Pre-owned"
    assert found["99 LEX"]["Status"] == "CHECK IT NOW"
    assert found["99 LEX"]["Vehicles after"] == ""
    assert found["OO70 LEX"]["Stock"] == "Unissued"
    assert result.warnings == ["Plates4Less showed 20 of 237 Current plates (first page only)"]
    assert "GBP 80" in result.markdown


def test_national_numbers_marks_enquiry_plates_without_prices() -> None:
    found = rows(run("national-numbers")[0])
    assert len(found) == 70
    rx = found["RX02 LEX"]
    assert (rx["Price"], rx["Total incl. VAT + GBP 80"], rx["Status"]) == (
        "£416.00",
        "£496.00",
        "Buy now",
    )
    assert rx["Style"] == "Current" and rx["Price basis"]
    enquire = found["AA03 LEX"]
    assert (enquire["Price"], enquire["Price basis"], enquire["Status"]) == (
        "",
        "",
        "Enquire for price",
    )


def test_national_numbers_searches_long_terms_on_its_search_page() -> None:
    """Its /initials-number-plates/<term> pages answer 404 for most longer terms (live
    run 2026-12-25), so every term goes to /search?search_key=, the site's own form."""
    route = plates.DEALERS["national-numbers"]
    url = "https://www.nationalnumbers.co.uk/search?search_key=LEXUS"
    assert route.search_url("LEXUS") == url
    assert route.target("https://nationalnumbers.co.uk/initials-number-plates/lexus") == url
    assert route.target(url) == url
    source = (_FIXTURES / "national-numbers-search-lexus.html").read_text()
    fetcher = FakeFetcher("http", reply=EngineReply("ok", 200, url, html=source))
    ctx = RouteContext(url, 5.0, chains.RequestOpts(), fetcher=fetcher, fetcher_id="http")
    result = asyncio.run(route.run(ctx))
    found = rows(result)
    assert result.title == "National Numbers plates for LEXUS"
    assert len(found) == 87
    assert found["LE57 XUS"]["Total incl. VAT + GBP 80"] == "£1,089.00"
    assert result.warnings == ["National Numbers showed 87 of 705 plates (this page only)"]


def test_a_missing_search_page_names_the_http_status() -> None:
    result, _ = run("national-numbers", EngineReply("failed", 404, CASES["national-numbers"][1]))
    assert result.status == "failed"
    assert result.reason == "National Numbers search unavailable (HTTP 404)"


def test_absolute_reg_reads_the_embedded_results() -> None:
    result = run("absolute-reg")[0]
    found = rows(result)
    assert len(found) == 42
    hy = found["HY10 LEX"]
    assert (hy["Price"], hy["Total incl. VAT + GBP 80"], hy["Style"], hy["Stock"]) == (
        "£165.00",
        "£278.00",
        "Current",
        "Unissued",
    )
    assert hy["Link"] == "https://absolutereg.co.uk/registration/HY10LEX"
    assert found["8 LEX"]["Stock"] == "Pre-owned" and found["8 LEX"]["Style"] == "Dateless"
    assert "Absolute Reg showed 10 of 20650 current plates" in result.warnings


def test_carreg_says_its_prices_have_no_stated_basis() -> None:
    result = run("carreg")[0]
    found = rows(result)
    assert len(found) == 28
    ab = found["AB23 LEX"]
    assert (ab["Price"], ab["Price basis"], ab["Total incl. VAT + GBP 80"]) == (
        "£278.00",
        plates.NOT_STATED,
        "",
    )
    assert ab["Stock"] == "Unissued" and ab["Link"] == "https://www.carreg.co.uk/viewplate/AB23LEX/"
    assert any("21,012 more" in w for w in result.warnings)


def test_a_blocked_reply_hands_over_to_the_chain() -> None:
    url = CASES["carreg"][1]
    result = run("carreg", EngineReply("blocked", 403, url, html="denied"))[0]
    assert (result.status, result.reason) == ("blocked", "CarReg blocked the search (HTTP 403)")


def test_a_page_without_plates_fails_over_to_the_chain() -> None:
    url = CASES["plates4less"][1]
    result = run("plates4less", EngineReply("ok", 200, url, html="<html><p>Nothing</p></html>"))[0]
    assert (result.status, result.reason) == ("failed", "Plates4Less showed no plates")


def test_style_comes_from_the_layout_when_the_dealer_omits_it() -> None:
    assert [plates.style_of(r) for r in ("AU70 LEX", "K50 LEX", "LEX 220D", "LEX 6")] == [
        "Current",
        "Prefix",
        "Suffix",
        "",
    ]


def test_each_dvla_page_name_matches_its_search_url() -> None:
    urls = plates.search_urls(plates.DVLA, "LEX")
    names = [plates.page_name(plates.DVLA, i) for i in range(len(urls))]
    assert list(zip(names, (url.split("?")[0].rsplit("/", 1)[1] for url in urls), strict=True)) == [
        ("all styles page", "results.html"),
        ("current plates page", "current-number-plates.html"),
        ("prefix plates page", "prefix-number-plates.html"),
    ]
