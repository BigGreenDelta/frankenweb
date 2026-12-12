"""Strict [session], [guard], [pacing] and [cache] max_bytes keys in chains.toml."""

import copy
import tomllib
from pathlib import Path

import pytest

from frankenweb import chains, core
from frankenweb.chains import ChainError, merge, parse
from frankenweb.guard import BudgetGuard
from frankenweb.pacing import Pacer
from frankenweb.secrets import TokenHolder

ROOT = Path(__file__).resolve().parents[1]
BASE = tomllib.loads((ROOT / "chains.toml").read_text())


def doc(**extra) -> dict:
    out = copy.deepcopy(BASE)
    out.update(extra)
    return out


def test_repo_defaults_parse_with_no_budget_and_aliexpress_paced():
    c = parse(BASE)
    assert c.guard is None and c.sessions == {}
    assert c.cache_max_bytes == chains.DEFAULT_CACHE_MAX_BYTES
    p = Pacer.from_chains(c)
    name, gap = p.queue("https://www.aliexpress.com/item/1.html")
    assert name.startswith("rule:") and gap[0] >= 0.5
    assert p.queue("https://de.aliexpress.us/x")[0] == name
    assert p.queue("https://example.com/")[1] == c.pacing_gap_s


def test_guard_session_and_pacing_tables_parse():
    c = parse(
        doc(
            guard={"day_credits": 20, "call_credits": 2.5, "ask": False},
            session={"shop": {"ref": "op://example-vault/shop/state", "domains": ["Shop.Example"]}},
            pacing={"gap_s": [0.1, 0.2], "rule": [{"match": ["A.example"], "gap_s": [1, 2]}]},
            cache={"default_ttl_s": 60, "max_bytes": 1000},
        )
    )
    assert c.guard == chains.GuardBudget(20.0, 2.5, False)
    assert c.sessions == {
        "shop": chains.SessionConf("op://example-vault/shop/state", ("shop.example",))
    }
    assert c.pacing_gap_s == (0.1, 0.2)
    assert c.pacing_rules == (chains.PaceRule((1.0, 2.0), ("a.example",)),)
    assert c.cache_max_bytes == 1000 and c.cache_default_ttl_s == 60


@pytest.mark.parametrize(
    ("extra", "says"),
    [
        ({"guard": {"day_credits": 5}}, "needs day_credits and call_credits"),
        ({"guard": {"day_credits": 5, "call_credits": 1, "budget": 3}}, "unknown key 'budget'"),
        ({"guard": {"day_credits": -1, "call_credits": 1}}, "at least 0"),
        ({"guard": {"day_credits": "5", "call_credits": 1}}, "number"),
        ({"guard": {"day_credits": True, "call_credits": 1}}, "number"),
        ({"guard": {"day_credits": float("nan"), "call_credits": 1}}, "at least 0"),
        ({"guard": {"day_credits": float("inf"), "call_credits": 1}}, "finite"),
        ({"guard": {"day_credits": 5, "call_credits": 1, "ask": "yes"}}, "true or false"),
        ({"guard": []}, "must be a table"),
        ({"session": {"x": {"ref": "https://x"}}}, "op:// reference"),
        ({"session": {"x": {"ref": "op://v/i/f", "cookies": "a=b"}}}, "unknown key 'cookies'"),
        ({"session": {"x": {"ref": "op://v/i/f", "domains": "a.example"}}}, "list of non-empty"),
        ({"session": {"x": "op://v/i/f"}}, "must be a table"),
        # review R6: refused here, not later in Core.load
        ({"session": {"foo": {"ref": "op://v/i/f"}}}, "session.foo.domains is required"),
        ({"session": {"foo": {"ref": "op://v/i/f", "domains": []}}}, "domains is required"),
        ({"session": {"Shop": {"ref": "op://v/i/f", "domains": ["a.example"]}}}, "session name"),
        ({"session": {"a b": {"ref": "op://v/i/f", "domains": ["a.example"]}}}, "session name"),
        ({"session": {"x": {"ref": "op://v/i/f", "domains": ["*.a.example"]}}}, "plain domain"),
        ({"session": {"x": {"ref": "op://v/i/f", "domains": ["a.example/p"]}}}, "plain domain"),
        ({"session": {"x": {"ref": "op://v/i/f", "domains": ["."]}}}, "plain domain"),
        ({"site": [{"match": "a.example/*", "session": "Shop"}]}, "session name"),
        ({"pacing": {"gap_s": [1]}}, "[low, high]"),
        ({"pacing": {"gap_s": [2, 1]}}, "high must not be below low"),
        ({"pacing": {"gap_s": [0, -1]}}, "at least 0"),
        ({"pacing": {"gap": [0, 1]}}, "unknown key 'gap'"),
        ({"pacing": {"rule": [{"match": ["a.example"]}]}}, "needs match and gap_s"),
        ({"pacing": {"rule": [{"match": ["a"], "gap_s": [0, 1], "x": 1}]}}, "unknown key 'x'"),
        ({"pacing": {"rule": {}}}, "array of tables"),
        ({"cache": {"max_bytes": 0}}, "at least 1"),
        ({"cache": {"max_bytes": "1G"}}, "integer"),
    ],
)
def test_strict(extra, says):
    with pytest.raises(ChainError, match=__import__("re").escape(says)):
        parse(doc(**extra))


def test_local_merge_of_the_new_tables():
    base = doc(
        guard={"day_credits": 5, "call_credits": 1},
        session={"aliexpress": {"ref": "op://v/a/f"}},
        pacing={"gap_s": [0, 0], "rule": [{"match": ["b.example"], "gap_s": [1, 1]}]},
    )
    local = {
        "guard": {"day_credits": 9},
        "session": {"aliexpress": {"ref": "op://v/local/f"}, "amazon": {"ref": "op://v/z/f"}},
        "pacing": {"rule": [{"match": ["a.example"], "gap_s": [2, 2]}]},
    }
    c = parse(merge(base, local))
    assert c.guard == chains.GuardBudget(9.0, 1.0, True)
    assert c.sessions["aliexpress"].ref == "op://v/local/f" and "amazon" in c.sessions
    assert [r.match for r in c.pacing_rules] == [("a.example",), ("b.example",)]


def test_core_load_builds_the_guard_cache_sessions_and_pacer(paths, make_gen, monkeypatch):
    from test_core import _loadable

    monkeypatch.delenv("FETCH_TIERS", raising=False)
    monkeypatch.setenv("SITE_SESSIONS", "amazon=op://v/amazon/f")
    _loadable(paths, make_gen)
    c = core.Core.load(paths, "g1", TokenHolder(), None)
    assert isinstance(c.guard, chains.DenyAll)
    assert c.cache is not None and c.cache.path.parent == paths.cache
    assert c.sessions is not None and set(c.sessions.refs) == {"amazon"}
    assert c.pacer is not None
    (paths.local / "chains.local.toml").write_text(
        '[guard]\nday_credits = 10\ncall_credits = 2\n[session.aliexpress]\nref = "op://v/ali/f"\n'
    )
    c2 = core.Core.load(paths, "g1", TokenHolder(), None)
    assert isinstance(c2.guard, BudgetGuard)
    assert c2.guard.ledger is not None and c2.guard.ledger.path == paths.data / "spend.sqlite"
    assert c2.sessions is not None and set(c2.sessions.refs) == {"aliexpress", "amazon"}


def test_a_session_that_parses_loads(monkeypatch):
    """Every [session.*] parse accepts, refs_from (Core.load) accepts too."""
    from frankenweb.sessions import refs_from

    c = parse(
        doc(
            session={
                "aliexpress": {"ref": "op://v/a/f"},  # built-in: domains optional
                "shop": {"ref": "op://v/s/f", "domains": ["Shop.Example.", "m\u00fcnchen.example"]},
            }
        )
    )
    refs = refs_from({n: (s.ref, s.domains) for n, s in c.sessions.items()})
    assert refs["shop"].spec.domains == ("shop.example", "xn--mnchen-3ya.example")
    assert refs["shop"].spec.covers("www.shop.example")
