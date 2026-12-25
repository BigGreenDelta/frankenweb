"""plate_search: the dealer routes' tables merged by registration, cheapest first."""

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from frankenweb import chains, routes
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


def make_router(paths: Paths, *, dvla: bool) -> Core:
    sites = chains.load(resolve(), use_local=False, env={}).sites
    loaded = routes.load()
    if dvla:
        sites = (chains.Site("dvlaregistrations.dvla.gov.uk/search/*", route="dvla-plates"), *sites)
        loaded["dvla-plates"] = FakeDvlaRoute()
    read = FakeFetcher("http", reply=dealer_reply)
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
    c30 = rows["C30 LEX"]
    assert c30["Cheapest total incl. VAT + GBP 80"] == "£776.00"
    assert c30["Cheapest at"] == "Plates4Less" and c30["Spread"] == "£23.00"
    assert "CarReg £553.00 (basis not stated)" in c30["Offers"]
    assert "National Numbers £799.00" in c30["Offers"]
    totals = [r[1] for r in table["rows"]]
    amounts = [float(t.split()[0].lstrip("£").replace(",", "")) for t in totals if t]
    assert amounts == sorted(amounts)
    assert totals[len(amounts) :] == [""] * (len(totals) - len(amounts))  # unpriced last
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
