"""Every site route case of the corpus, offline, through the runner with the routes loaded.

The route-data fixtures hold every request a route makes (the page and the Amazon swatch
price calls; the two Arctic Shift calls). A request the recording lacks fails the test.
AliExpress cases are live-only (a logged-in session shapes the page): see
test_route_aliexpress.py for its offline checks on the fork's recorded API answers.

thingiverse-benchy: the recording is the served page only. The API answers the route
reads come from the browser, which no plain-http recording holds, so the fake browser
plays the shell page with synthetic answers in the shape of the site's own.
"""

import asyncio
import copy
import json
import tomllib

import pytest
from routefakes import CORPUS, REPO, Replay

from frankenweb import chains, routes
from frankenweb.engines.base import Captured, EngineContext, EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.engines.trafilatura import MainContent
from frankenweb.envelope.types import Links, ProductFacts, Table, Variants
from frankenweb.routes import amazon

CASES = {c["id"]: c for c in tomllib.loads((REPO / "corpus" / "corpus.toml").read_text())["case"]}
BASE = tomllib.loads((REPO / "chains.toml").read_text())
MAIN = MainContent(EngineContext("trafilatura", "2.3.1"))
ROUTED = sorted(
    cid
    for cid, case in CASES.items()
    if any(w.startswith("route:") for w in case["expect"].get("winners", []))
    or case.get("fixture", {}).get("replay") == "route-data"
)
OFFLINE = [cid for cid in ROUTED if not CASES[cid].get("live_only")]

THING = {
    "id": 763622,
    "name": "#3DBenchy - The jolly 3D printing torture-test by CreativeTools.se",
    "public_url": "https://www.thingiverse.com/thing:763622",
    "created_at": "2015-04-09T10:00:00+00:00",
    "creator": {"name": "a-designer", "public_url": "https://www.thingiverse.com/a-designer"},
    "license": "Creative Commons - Attribution - No Derivatives",
    "like_count": 1000,
    "collect_count": 900,
    "make_count": 800,
    "remix_count": 70,
    "comment_count": 60,
    "file_count": 2,
    "download_count": 5000,
    "details_parts": [
        {
            "type": "summary",
            "name": "Summary",
            "data": [{"content": "<p>" + "A small boat for testing printers. " * 20 + "</p>"}],
        }
    ],
}
FILES = [
    {
        "name": "3DBenchy.stl",
        "size": 11_284_684,
        "public_url": "https://www.thingiverse.com/download:1",
    },
    {
        "name": "3DBenchy.3mf",
        "size": 3_000_000,
        "public_url": "https://www.thingiverse.com/download:2",
    },
]


def thing_browser(case_id: str) -> FakeBrowser:
    manifest = json.loads((CORPUS / case_id / "manifest.json").read_text())
    page = (CORPUS / case_id / manifest["exchanges"][0]["body"]).read_text()
    base = "https://www.thingiverse.com/api"
    captured = [
        Captured(
            f"{base}/v2/things/763622/complete", 200, "application/json", json.dumps(THING).encode()
        ),
        Captured(
            f"{base}/things/763622/files", 200, "application/json", json.dumps(FILES).encode()
        ),
    ]
    url = CASES[case_id]["url"]
    return FakeBrowser(
        "patchright-stealth",
        reply=EngineReply("ok", 200, url, "text/html", html=page, captured=captured),
    )


def run_case(case_id: str):
    http = Replay(case_id)
    stealth = (
        thing_browser(case_id)
        if case_id == "thingiverse-benchy"
        else FakeBrowser("patchright-stealth")
    )
    paid = FakeFetcher("fake-paid")
    d = copy.deepcopy(BASE)
    d["steps"].update(
        http=["http-replay"], browser=[], stealth=["patchright-stealth"], paid=["fake-paid"]
    )
    engines = {
        "http-replay": chains.Slot(http, "free"),
        "patchright-stealth": chains.Slot(stealth, "free"),
        "fake-paid": chains.Slot(paid, "paid"),
    }
    runner = chains.Runner(chains.parse(d), engines, MAIN, env={}, routes=routes.load())
    res = asyncio.run(runner.run(CASES[case_id]["url"], 5))
    return res, http, paid


def priced(price, currency: str) -> bool:
    return price is not None and price.amount > 0 and price.currency == currency


def check_blocks(res, specs: list[dict]) -> None:
    for spec in specs:
        if spec["type"] == "product_facts":
            facts = [b for b in res.blocks if isinstance(b, ProductFacts)]
            assert len(facts) == 1
            if spec.get("priced"):
                assert priced(facts[0].price, spec["currency"]), facts[0]
        elif spec["type"] == "variants":
            (var,) = [b for b in res.blocks if isinstance(b, Variants)]
            assert len(var.rows) >= spec.get("min_rows", 0)
            assert len(var.rows) <= spec.get("max_rows", 10**6)
            if spec.get("priced"):
                prices = [r.price for r in var.rows if r.price is not None]
                assert prices and all(priced(p, spec["currency"]) for p in prices)
        else:
            raise AssertionError(f"no check for block type {spec['type']}")


def check(res, name: str, spec: dict) -> None:
    md = res.markdown
    if name == "not-page-frame":
        assert not amazon.product_shell(res.final_url, md) and "## Product facts" in md
    elif name == "comment-depth":
        depths = [
            (len(line) - len(line.lstrip(" "))) // 2
            for line in md.splitlines()
            if line.lstrip().startswith("- **u/")
        ]
        assert max(depths) >= spec["min"]
    elif name == "file-list":
        (links,) = [b for b in res.blocks if isinstance(b, Links)]
        assert len(links.items) >= spec["min"]
    elif name == "counts":
        assert any(isinstance(b, Table) and b.caption == "Stats" for b in res.blocks)
        assert "- **Stats:** Likes" in md
    else:
        raise AssertionError(f"no check named {name}")


def test_every_route_case_is_covered():
    assert {
        "amazon-variants-1d",
        "amazon-variants-2d",
        "amazon-frame-only",
        "reddit-thread-old",
        "thingiverse-benchy",
    } <= set(OFFLINE)
    named = {
        w.removeprefix("route:")
        for c in CASES.values()
        for w in c["expect"].get("winners", [])
        if w.startswith("route:")
    }
    assert named <= routes.NAMES


@pytest.mark.parametrize("case_id", OFFLINE)
def test_route_case_offline(case_id):
    case = CASES[case_id]
    exp = case["expect"]
    res, http, paid = run_case(case_id)
    assert http.unknown == [], f"requests the recording lacks: {http.unknown}"
    assert paid.calls == []
    assert res.status in exp["status"], res.tiers_tried
    winners = [w for w in exp.get("winners", [])] or ["route:reddit-json"]
    assert res.step in winners, res.tiers_tried
    assert res.tiers_tried[0].startswith(res.step + ": ok")
    body = f"{res.title}\n{res.markdown}"
    for text in exp.get("must_contain", []):
        assert text in body, text
    assert len(res.markdown) >= exp.get("min_chars", 0)
    check_blocks(res, exp.get("blocks", []))
    for spec in exp.get("checks", []):
        check(res, spec["name"], spec)
