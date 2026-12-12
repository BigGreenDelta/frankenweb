"""One host spelling for the pacer, the cache and sessions (review R2)."""

import asyncio

import pytest
from test_pacing_logs import Clock, pacer

from frankenweb.cache import make_key, normalize_url, ttl_for
from frankenweb.chains import CacheRule, Site
from frankenweb.hosts import canonical_host, canonical_netloc, url_host
from frankenweb.sessions.sites import SITES

SPELLINGS = [
    "https://www.aliexpress.com/x",  # the control
    "https://WWW.AliExpress.COM/x",
    "https://www.aliexpress.com./x",  # absolute DNS name
    "https://www.aliexpress.com../x",
    "https://www.aliexpress。com/x",  # ideographic full stop
    "https://www.aliexpress．com/x",  # fullwidth full stop
    "https://www.aliexpress.com:443/x",
    "https://user@www.aliexpress.com/x",
]


@pytest.mark.parametrize("url", SPELLINGS)
def test_every_spelling_lands_in_the_rule_queue(url):
    p = pacer(Clock())
    assert p.queue(url) == ("rule:0", (0.5, 3.0))


def test_a_trailing_dot_does_not_skip_the_gap():
    c = Clock()
    p = pacer(c)

    async def go():
        await p.wait("https://www.aliexpress.com/a")
        await p.wait("https://www.aliexpress.com./a")
        await p.wait("https://www.aliexpress.com/b")

    asyncio.run(go())
    assert c.slept == [3.0, 3.0]


def test_unicode_and_punycode_share_one_queue():
    p = pacer(Clock(), rules=())
    a = p.queue("https://münchen.example/a")
    b = p.queue("https://xn--mnchen-3ya.example/a")
    c = p.queue("https://XN--MNCHEN-3YA.example./a")
    assert a == b == c and a[0] == "host:xn--mnchen-3ya.example"


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("WWW.Example.COM.", "www.example.com"),
        ("www.example。com", "www.example.com"),
        ("münchen.example", "xn--mnchen-3ya.example"),
        ("a_b.example.", "a_b.example"),  # IDNA refuses "_": the rest still applies
        ("::1", "::1"),
        ("", ""),
    ],
)
def test_canonical_host(raw, want):
    assert canonical_host(raw) == want


def test_url_host_and_netloc():
    assert url_host("https://WWW.Example.com.:8443/p") == "www.example.com"
    assert url_host("http://[::1") == ""  # unparsable
    assert canonical_netloc("https", "u:p@WWW.Example.com.:443") == "u:p@www.example.com"
    assert canonical_netloc("http", "Example.com:8080") == "example.com:8080"
    assert canonical_netloc("http", "[::1]:80") == "[::1]"


def test_the_cache_key_and_keep_time_agree_across_spellings():
    keys = {make_key(u) for u in SPELLINGS if "user@" not in u}
    assert len(keys) == 1
    assert normalize_url("https://www.aliexpress.com./x") == "https://www.aliexpress.com/x"
    rules = (CacheRule(ttl_s=60, match=("*.aliexpress.com",)),)
    assert ttl_for("www.aliexpress.com.", "text/html", rules, 5) == 60
    assert ttl_for("www.aliexpress。com", "text/html", rules, 5) == 60


def test_session_domains_and_site_rules_agree_across_spellings():
    ali = SITES["aliexpress"]
    assert ali.covers("www.aliexpress.com.")
    assert ali.covers("WWW.ALIEXPRESS。COM")
    assert not ali.covers("evil-aliexpress.com.")
    site = Site(match="www.aliexpress.com/item/*")
    assert site.matches("https://www.aliexpress.com./item/1.html")
