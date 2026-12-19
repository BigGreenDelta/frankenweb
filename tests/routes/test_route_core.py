"""The core's S2.2 hooks: the browser gate before any engine, the routes, blocks in the envelope."""

import copy
import json
import tomllib

from public_app import authenticated
from routefakes import REPO, Replay
from starlette.testclient import TestClient

from frankenweb import chains, core, routes, stats
from frankenweb.engines import _browser
from frankenweb.engines.base import EngineContext
from frankenweb.engines.trafilatura import MainContent
from frankenweb.kinds import browsers
from frankenweb.secrets import TokenHolder
from frankenweb.sessions import OpSessionStore

CHAINS_TOML = """
schema = 1
[steps]
http = ["http"]
browser = ["playwright-page"]
stealth = []
vpn = []
docs = []
paid = []
[convert]
main_content = "trafilatura"
[chain.default]
steps = ["http", "browser", "paid"]
min_chars = 400
[chain.documents]
steps = ["docs", "paid"]
min_chars = 0
"""


ENGINES_TOML = """
[engines.trafilatura]
kind = "pypi"
group = "core"
package = "trafilatura"
version = "==2.3.1"
entry = "frankenweb.engines.trafilatura:MainContent"
licence = "Apache-2.0"
cost = "free"

[engines.playwright-page]
kind = "pypi"
group = "core"
package = "playwright"
version = "==1.66.0"
entry = "frankenweb.engines.playwright:PlaywrightBrowser"
licence = "Apache-2.0"
cost = "free"
"""


def generation(paths, make_gen):
    engines_toml = paths.defaults / "engines.toml"
    engines_toml.write_text(engines_toml.read_text() + ENGINES_TOML)
    (paths.defaults / "chains.toml").write_text(CHAINS_TOML)
    entry = {"run_mode": "inproc", "kind": "pypi", "group": "core"}
    make_gen(
        "g1",
        {
            "genid": "g1",
            "groups": {},
            "engines": {
                "http": {
                    **entry,
                    "resolved": "scrapling==0.5.1",
                    "entry": "frankenweb.engines.scrapling:HttpEngine",
                },
                "trafilatura": {
                    **entry,
                    "resolved": "trafilatura==2.3.1",
                    "entry": "frankenweb.engines.trafilatura:MainContent",
                },
                "playwright-page": {
                    **entry,
                    "resolved": "playwright==1.66.0",
                    "entry": "frankenweb.engines.playwright:PlaywrightBrowser",
                },
            },
        },
    )


def test_the_browser_gate_runs_before_any_engine_and_a_problem_keeps_browsers_off(
    paths, make_gen, monkeypatch
):
    generation(paths, make_gen)
    order: list[str] = []
    real_init = _browser.PageBrowser.__init__

    def prepare(doc, environ=None):
        order.append("prepare")
        assert doc["genid"] == "g1"
        return "browsers stay off: op shares our uid"

    def init(self, ctx):
        order.append("browser engine")
        real_init(self, ctx)

    monkeypatch.setattr(browsers, "prepare_environ", prepare)
    monkeypatch.setattr(_browser.PageBrowser, "__init__", init)
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert order[0] == "prepare" and order.count("prepare") == 1
    assert c.browser_problem == "browsers stay off: op shares our uid"
    assert "playwright-page" not in c.slots and c.health["playwright-page"]["ok"] is False
    assert c.health["playwright-page"]["detail"] == c.browser_problem
    assert set(c.routes) == routes.NAMES

    monkeypatch.setattr(browsers, "prepare_environ", lambda doc, environ=None: None)
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert c.browser_problem is None and "playwright-page" in c.slots
    assert isinstance(c.slots["playwright-page"].engine, _browser.PageBrowser)


def test_route_blocks_reach_the_envelope_and_the_stats_row(paths, amazon_quiet):
    http = Replay("amazon-variants-1d")
    d = copy.deepcopy(tomllib.loads((REPO / "chains.toml").read_text()))
    d["steps"].update(http=[http.id], browser=[], stealth=[], paid=[])
    rec = stats.Recorder(paths.stats_db)
    c = core.Core(
        paths=paths,
        generation="gen1",
        tokens=TokenHolder(),
        recorder=rec,
        fetchers=[http],
        main_content=MainContent(EngineContext("trafilatura", "2.3.1")),
        slots={http.id: chains.Slot(http, "free")},
        chains=chains.parse(d),
        routes=routes.load(),
    )
    client = TestClient(authenticated(c))
    r = client.post(
        "/v0/fetch", json={"url": "https://www.amazon.co.uk/dp/B0GC4RH7HT?th=1", "format": "json"}
    )
    assert r.status_code == 200
    env = json.loads(r.json()["blocks"][0])
    assert env["status"] == "ok" and env["engine"]["step"] == "route:amazon-variants"
    kinds = [b["type"] for b in env["blocks"]]
    assert kinds[:2] == ["product_facts", "variants"]
    assert kinds.count("links") == 1 and "table" in kinds
    assert set(kinds[2:]) <= {"links", "images", "table"}
    assert env["blocks"][0]["price"] == {"amount": 17.19, "currency": "GBP", "offer_type": "new"}
    assert len(env["blocks"][1]["rows"]) == 2
    rec.close()
    (row,) = stats.recent(paths.stats_db, 10)
    assert row["domain"] == "www.amazon.co.uk" and row["status"] == "ok"
    assert row["route"] == "amazon-variants"
    assert "B0GC4RH7HT" not in json.dumps(row)
    assert http.unknown == []


def test_core_runner_hands_over_routes_and_sessions(paths):
    store = OpSessionStore({}, TokenHolder())
    c = core.Core(
        paths=paths,
        generation="g",
        tokens=TokenHolder(),
        recorder=None,
        routes=routes.load(),
        sessions=store,
    )
    runner = c.runner()
    assert set(runner.routes) == routes.NAMES and runner.sessions is store
