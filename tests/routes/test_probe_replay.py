"""Offline producer checks at the private corpus boundary."""

import asyncio

import pytest
from test_corpus_probe import CASES, reader
from test_route_aliexpress import FIX, A, pdp_capture

from frankenweb import chains, stats
from frankenweb.corpus.probe import probe
from frankenweb.engines.base import EngineReply
from frankenweb.engines.fakes import FakeBrowser, FakeFetcher
from frankenweb.paths import Paths


@pytest.mark.parametrize("reverse", [True, False])
def test_mixed_slider_stops_before_description(paths: Paths, reverse: bool) -> None:
    case = CASES["aliexpress-item-a-logged-out"]
    captures = [pdp_capture(A), pdp_capture(A, body=(FIX / "punish.jsonp").read_bytes())]
    if reverse:
        captures.reverse()
    browser = FakeBrowser(
        "patchright-stealth", reply=EngineReply("ok", 200, case["url"], captured=captures)
    )
    http = FakeFetcher("http")
    core = reader(paths, http)
    core.slots[browser.id] = chains.Slot(browser, "free")
    result = asyncio.run(probe(core, case, stats.Call("crawl"), []))
    assert result["stop"] == "aliexpress-slider"
    assert len(browser.calls) == 1 and not http.calls
