import os
import sqlite3
import stat
from dataclasses import replace

import pytest

from frankenweb.cache import (
    Cache,
    EntryGone,
    Hit,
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
    assert cache.entry(stored.ref, stored.cached_at).envelope["url"] == url
    now[0] += 1
    with pytest.raises(EntryGone, match="fresh=true"):
        cache.entry(stored.ref, stored.cached_at)


def test_writes_do_not_extend_ttl_or_cursor_grace(cache, now):
    url = "https://both.example/"
    key = make_key(url)
    now[0] += 0.5
    hits = [cache.put(key, env(url)) for _ in range(11)]
    assert len({hit.ref for hit in hits}) == 11
    last = hits[-1]
    now[0] += 59.75
    assert cache.get(key).age_s == 59.75
    now[0] += 0.25
    assert cache.get(key) is None
    assert cache.entry(last.ref, last.cached_at).age_s == 60
    now[0] += cache.grace_s
    with pytest.raises(EntryGone):
        cache.entry(last.ref, last.cached_at)


def test_a_replaced_entry_breaks_the_old_cursor(cache, now):
    k = make_key("https://example.com/")
    first = cache.put(k, env(body="one"))
    second = cache.put(k, env(body="two"))
    assert first is not None and second is not None
    assert first.cached_at == second.cached_at and first.ref != second.ref
    with pytest.raises(EntryGone):
        cache.entry(first.ref, first.cached_at)
    assert cache.entry(second.ref, second.cached_at).envelope["markdown"] == "two"
    with pytest.raises(EntryGone):
        cache.entry(make_key("https://other.example/") + "." + second.version, second.cached_at)
    with pytest.raises(EntryGone):  # a bare key names no version
        cache.entry(k, second.cached_at)


def test_a_reput_after_eviction_in_the_same_second_breaks_the_old_cursor(tmp_path, now):
    """Review R8 (C2b): the old row is gone, so cached_at alone cannot tell them apart."""
    c = Cache(tmp_path / "c", chains(cache_max_bytes=4000), clock=lambda: now[0])
    k = make_key("https://example.com/k")
    one = c.put(k, env("https://example.com/k", body="one"))
    assert one is not None
    for i in range(3):  # fill the cap in the same second: k goes as least recently used
        u = f"https://example.com/{i}"
        c.put(make_key(u), env(u, body=os.urandom(1200).hex()))
    assert c.get(k) is None  # control: k was evicted
    two = c.put(k, env("https://example.com/k", body="two, different"))
    assert two is not None and two.cached_at == one.cached_at  # same second, same time
    with pytest.raises(EntryGone):
        c.entry(one.ref, one.cached_at)
    assert c.entry(two.ref, two.cached_at).envelope["markdown"] == "two, different"


def test_racing_puts_never_let_a_cursor_read_the_other_page(tmp_path, now):
    """Review R8 (Q3): two threads put under one key in the same second."""
    import threading

    c = Cache(tmp_path / "c", chains(), clock=lambda: now[0])
    k = make_key("https://example.com/race")
    for trial in range(50):
        got: dict[str, Hit | None] = {}

        def put(body: str, got: dict[str, Hit | None] = got) -> None:
            got[body] = c.put(k, env("https://example.com/race", body=body))

        threads = [threading.Thread(target=put, args=(b,)) for b in (f"a{trial}", f"b{trial}")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for body, hit in got.items():
            assert hit is not None
            try:
                read = c.entry(hit.ref, hit.cached_at)
            except EntryGone:
                continue
            assert read.envelope["markdown"] == body


def test_one_entry_larger_than_the_cap_keeps_the_rest(tmp_path, now):
    """Review N2: it would have pushed every other entry out, then itself."""
    c = Cache(tmp_path / "c", chains(cache_max_bytes=3000), clock=lambda: now[0])
    small = make_key("https://example.com/s")
    c.put(small, env("https://example.com/s"))
    big = make_key("https://example.com/b")
    assert c.put(big, env("https://example.com/b", body=os.urandom(4000).hex())) is None
    assert c.get(small) is not None and c.get(big) is None


def test_an_older_cache_file_starts_empty(tmp_path, now):
    folder = tmp_path / "c"
    folder.mkdir()
    with sqlite3.connect(folder / "fetch.sqlite") as db:
        db.execute("CREATE TABLE entries (key TEXT PRIMARY KEY, cached_at REAL NOT NULL)")
        db.execute("INSERT INTO entries VALUES ('x', 1)")
    c = Cache(folder, chains(), clock=lambda: now[0])
    k = make_key("https://example.com/")
    assert c.put(k, env()) is not None and c.get(k) is not None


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
        c.entry(k + ".0011223344556677", "2025-12-12T12:00:00Z")
    c.close()
    assert c.put(k, env()) is None
    assert "cache write failed" in caplog.text
