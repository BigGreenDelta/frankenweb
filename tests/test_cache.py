import os
import sqlite3
import stat
from dataclasses import replace

import pytest

from frankenweb.cache import (
    Cache,
    EntryGone,
    make_key,
    normalize_url,
    ttl_for,
)
from frankenweb.chains import CacheRule, http_only
from frankenweb.engines.base import PageWait

T0 = 1_765_540_800.0
RULES = (
    CacheRule(1800, match=("www.amazon.co.uk", "*.aliexpress.com")),
    CacheRule(2_592_000, content_types=("application/pdf",)),
    CacheRule(0, match=("nocache.example",)),
    CacheRule(60, match=("both.example",), content_types=("text/html",)),
)


def chains(**kw):
    return replace(http_only(["http"]), cache_rules=RULES, cache_default_ttl_s=86400, **kw)


def env(url="https://example.com/a", status="ok", ctype="text/html", body="# Page\n\ntext"):
    return {"url": url, "status": status, "content_type": ctype, "markdown": body, "warnings": []}


@pytest.fixture
def now():
    return [T0]


@pytest.fixture
def cache(tmp_path, now):
    c = Cache(tmp_path / "cache", chains(), clock=lambda: now[0])
    yield c
    c.close()


def test_key_is_opaque_and_separates_what_changes_content():
    k = make_key("https://Example.com/a#section")
    assert k == make_key("https://example.com/a")
    assert len(k) == 64 and "example" not in k
    assert make_key("https://example.com/a", session="aliexpress") != k
    assert "aliexpress" not in make_key("https://example.com/a", session="aliexpress")
    assert make_key("https://example.com/a", ocr=True) != k
    assert make_key("https://example.com/a", wait=PageWait(selector="#x")) != k
    assert make_key("https://example.com/a", wait=PageWait()) == k  # no explicit wait
    assert make_key("https://example.com/a?b=1") != k


def test_hash_routes_stay_in_the_key():
    assert normalize_url("https://x.example/t#/a") != normalize_url("https://x.example/t#/b")
    assert normalize_url("https://x.example/t#!/a").endswith("#!/a")
    assert normalize_url("https://x.example/t#top") == "https://x.example/t"


@pytest.mark.parametrize(
    ("host", "ctype", "ttl"),
    [
        ("www.amazon.co.uk", "text/html", 1800),
        ("de.aliexpress.com", "text/html", 1800),
        ("aliexpress.com", "text/html", 86400),  # *.aliexpress.com needs a subdomain
        ("arxiv.org", "application/pdf; qs=0.001", 2_592_000),
        ("nocache.example", "text/html", 0),
        ("both.example", "text/html", 60),
        ("both.example", "application/json", 86400),  # every key of a rule must match
        ("example.com", "", 86400),
    ],
)
def test_ttl_rules(host, ctype, ttl):
    assert ttl_for(host, ctype, RULES, 86400) == ttl


def test_put_then_get_until_the_ttl(cache, now):
    url = "https://www.amazon.co.uk/dp/1"
    k = make_key(url)
    stored = cache.put(k, env(url))
    assert stored is not None
    assert stored.cached_at == "2025-12-12T12:00:00Z"
    assert stored.expires_at == "2025-12-12T12:30:00Z"
    now[0] += 1799
    hit = cache.get(k)
    assert hit is not None and hit.envelope["markdown"] == "# Page\n\ntext"
    assert hit.age_s == 1799 and hit.cached_at == stored.cached_at
    now[0] += 1
    assert cache.get(k) is None


@pytest.mark.parametrize("status", ["blocked", "error", None])
def test_only_pages_are_cached(cache, status):
    k = make_key("https://example.com/")
    assert cache.put(k, env(status=status)) is None
    assert cache.get(k) is None


def test_partial_is_cached(cache):
    k = make_key("https://example.com/")
    assert cache.put(k, env(status="partial")) is not None


def test_ttl_zero_stores_nothing(cache):
    k = make_key("https://nocache.example/")
    assert cache.put(k, env("https://nocache.example/")) is None
    assert cache.size() == 0


def test_a_ttl_edit_applies_to_stored_entries(tmp_path, now):
    c = Cache(tmp_path / "c", chains(), clock=lambda: now[0])
    k = make_key("https://example.com/")
    c.put(k, env())
    c.close()
    now[0] += 120
    shorter = replace(chains(), cache_default_ttl_s=60)
    c2 = Cache(tmp_path / "c", shorter, clock=lambda: now[0])
    assert c2.get(k) is None


def test_cursor_entry_lives_an_hour_past_the_ttl_then_is_gone(cache, now):
    url = "https://www.amazon.co.uk/dp/1"
    k = make_key(url)
    stored = cache.put(k, env(url))
    assert stored is not None
    now[0] += 1800 + 3599
    assert cache.get(k) is None
    assert cache.entry(k, stored.cached_at).envelope["url"] == url
    now[0] += 1
    with pytest.raises(EntryGone, match="fresh=true"):
        cache.entry(k, stored.cached_at)


def test_a_replaced_entry_breaks_the_old_cursor(cache, now):
    k = make_key("https://example.com/")
    first = cache.put(k, env(body="one"))
    second = cache.put(k, env(body="two"))  # same second: cached_at still moves on
    assert first is not None and second is not None
    assert first.cached_at != second.cached_at
    with pytest.raises(EntryGone):
        cache.entry(k, first.cached_at)
    assert cache.entry(k, second.cached_at).envelope["markdown"] == "two"
    with pytest.raises(EntryGone):
        cache.entry(make_key("https://other.example/"), second.cached_at)


def test_stored_envelope_says_when_it_was_cached(cache):
    k = make_key("https://example.com/")
    cache.put(k, env())
    hit = cache.get(k)
    assert hit is not None
    assert hit.envelope["cached_at"] == hit.cached_at
    assert hit.envelope["expires_at"] == hit.expires_at


def test_size_cap_evicts_least_recently_used(tmp_path, now):
    c = Cache(tmp_path / "c", chains(cache_max_bytes=3000), clock=lambda: now[0])
    keys = []
    for i in range(6):
        now[0] += 1
        k = make_key(f"https://example.com/{i}")
        body = os.urandom(600).hex()  # does not compress
        c.put(k, env(f"https://example.com/{i}", body=body))
        keys.append(k)
        if i == 0:
            continue
        now[0] += 1
        assert c.get(keys[0]) is not None  # keep the first one in use
    assert c.size() <= 3000
    assert c.get(keys[0]) is not None
    assert c.get(keys[1]) is None
    assert c.get(keys[-1]) is not None


def test_sweep_drops_expired_entries(cache, now):
    k = make_key("https://www.amazon.co.uk/dp/1")
    cache.put(k, env("https://www.amazon.co.uk/dp/1"))
    now[0] += 1800 + 3600
    cache.sweep()
    assert cache.size() == 0


def test_modes(cache, tmp_path):
    assert stat.S_IMODE(os.stat(tmp_path / "cache").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(cache.path).st_mode) == 0o600


def test_a_broken_cache_is_a_miss(tmp_path, now, caplog):
    c = Cache(tmp_path / "c", chains(), clock=lambda: now[0])
    k = make_key("https://example.com/")
    c.put(k, env())
    with sqlite3.connect(c.path) as db:
        db.execute("UPDATE entries SET body = x'00'")
    assert c.get(k) is None
    with pytest.raises(EntryGone):
        c.entry(k, "2025-12-12T12:00:00Z")
    c.close()
    assert c.put(k, env()) is None
    assert "cache write failed" in caplog.text
