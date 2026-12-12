import asyncio
import io
import json
import logging

import pytest

from frankenweb.chains import PaceRule
from frankenweb.logs import JsonFormatter, Redactor, fetch_line
from frankenweb.pacing import Pacer
from frankenweb.sessions import OpSessionStore, refs_from

ALI = PaceRule((0.5, 3.0), ("aliexpress.com", "*.aliexpress.com", "*.aliexpress.us"))


class Clock:
    def __init__(self) -> None:
        self.t = 100.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.slept.append(round(s, 3))
        self.t += s


def pacer(clock: Clock, gap=(0.0, 0.0), rules=(ALI,), pick=None) -> Pacer:
    return Pacer(gap, rules, clock.now, clock.sleep, pick or (lambda lo, hi: hi))


def test_one_queue_per_rule_spaces_its_hosts():
    c = Clock()
    p = pacer(c)

    async def go():
        for url in (
            "https://www.aliexpress.com/item/1.html",
            "https://de.aliexpress.us/item/2.html",
            "https://aliexpress.com/x",
        ):
            await p.wait(url)

    asyncio.run(go())
    assert c.slept == [3.0, 3.0]


def test_other_hosts_get_their_own_queue_and_the_default_gap():
    c = Clock()
    p = pacer(c, gap=(0.2, 0.8))

    async def go():
        await p.wait("https://a.example/1")
        await p.wait("https://b.example/1")  # another host: no wait
        await p.wait("https://a.example/2")
        await p.wait("https://evil-aliexpress.com/")  # not the rule's hosts

    asyncio.run(go())
    assert c.slept == [0.8]


def test_no_gap_means_no_pacing():
    c = Clock()
    p = pacer(c, rules=())

    async def go():
        for _ in range(3):
            assert await p.wait("https://a.example/") == 0.0

    asyncio.run(go())
    assert c.slept == []


def test_time_already_passed_counts():
    c = Clock()
    p = pacer(c)

    async def go():
        await p.wait("https://www.aliexpress.com/1")
        c.t += 2.0
        return await p.wait("https://www.aliexpress.com/2")

    waited = asyncio.run(go())
    assert c.slept == [1.0] and waited == 1.0


def test_parallel_requests_go_one_at_a_time():
    c = Clock()
    p = pacer(c)

    async def go():
        await asyncio.gather(*(p.wait(f"https://www.aliexpress.com/{i}") for i in range(4)))

    asyncio.run(go())
    assert c.slept == [3.0, 3.0, 3.0]


def test_uses_the_random_gap_between_low_and_high():
    c = Clock()
    seen = []

    def pick(lo, hi):
        seen.append((lo, hi))
        return 1.25

    p = pacer(c, pick=pick)

    async def go():
        await p.wait("https://www.aliexpress.com/1")
        await p.wait("https://www.aliexpress.com/2")

    asyncio.run(go())
    assert seen == [(0.5, 3.0)] and c.slept == [1.25]


def test_bad_urls_are_not_paced():
    c = Clock()
    p = pacer(c, gap=(1, 1))
    assert asyncio.run(p.wait("not a url")) == 0.0
    assert p.queue("http://[::1")[0] == ""


def record(msg: str, *args, fw=None, exc=None) -> logging.LogRecord:
    r = logging.LogRecord("frankenweb.core", logging.INFO, __file__, 1, msg, args, exc)
    if fw is not None:
        r.fw = fw
    return r


def test_json_lines_keep_allowlisted_fields_only():
    line = JsonFormatter().format(
        record(
            "fetch",
            fw={
                "domain": "www.aliexpress.com",
                "status": "ok",
                "url": "https://www.aliexpress.com/item/1.html?token=abc",
                "cookies": [{"value": "c"}],
            },
        )
    )
    data = json.loads(line)
    assert data["domain"] == "www.aliexpress.com" and data["status"] == "ok"
    assert "url" not in data and "cookies" not in data and "token=abc" not in line


def test_exceptions_are_logged_by_type_only():
    try:
        raise ValueError("https://x.example/?q=secret")
    except ValueError:
        import sys

        line = JsonFormatter().format(record("failed", exc=sys.exc_info()))
    assert json.loads(line)["exc"] == "ValueError" and "secret" not in line


def test_redactor_scrubs_held_values_from_any_logger():
    red = Redactor()
    red.hold("aliexpress", ["canary-cookie-1", "short", 5])  # ty: ignore[invalid-argument-type]
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    h.addFilter(red)
    log = logging.getLogger("test.redactor")
    log.addHandler(h)
    log.propagate = False
    log.setLevel(logging.INFO)
    try:
        log.warning("engine said %s", "Set-Cookie: a=canary-cookie-1; short")
        fetch_line(log, domain="x.example", status="canary-cookie-1")
        red.drop("aliexpress")
        log.warning("after %s", "canary-cookie-1")
    finally:
        log.removeHandler(h)
    lines = buf.getvalue().splitlines()
    assert "canary-cookie-1" not in lines[0] and "<secret>" in lines[0]
    assert "short" in lines[0]  # too short to be held
    assert json.loads(lines[1])["status"] == "<secret>"
    assert "canary-cookie-1" in lines[2]  # dropped values are no longer scrubbed


@pytest.mark.parametrize("loaded_then_cleared", [True])
def test_the_session_store_tells_the_redactor(loaded_then_cleared):
    state = {"cookies": [{"name": "a", "value": "canary-value-xyz", "domain": ".aliexpress.com"}]}

    class Reader:
        loaded = True

        def read(self, ref):
            return json.dumps(state).encode()

    red = Redactor()
    reader = Reader()
    s = OpSessionStore(refs_from({"aliexpress": ("op://v/i/f", ())}), reader, watch=red)
    asyncio.run(s.get("aliexpress"))
    assert red.scrub("x canary-value-xyz") == "x <secret>"
    reader.loaded = False
    with pytest.raises(Exception):  # noqa: B017 - locked
        asyncio.run(s.get("aliexpress"))
    assert red.scrub("canary-value-xyz") == "canary-value-xyz"
