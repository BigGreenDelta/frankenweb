"""Polite pacing per domain: fetches to one site leave one at a time, spaced out.

Every engine call that leaves this machine's IP for a site waits its turn here:
the http and browser steps, the document bytes fetch and Firecrawl Local's scrape.
Paid and free-remote engines are not paced (their requests leave from the
provider's servers), and neither are cache hits or document parses of bytes
already fetched.

Requests are let out in arrival order, and each starts a random gap (uniform
between low and high seconds) after the one before it to the same queue. The gap
only spaces requests out; it never retries or changes one. A [[pacing.rule]] in
chains.toml gives its hosts one shared queue and their own gap (AliExpress is
conservative); any other host gets a queue of its own with [pacing] gap_s.
"""

import asyncio
import fnmatch
import random
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .chains import Chains, PaceRule


@dataclass
class _Turns:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_start: float | None = None


class Pacer:
    def __init__(
        self,
        default_gap_s: tuple[float, float] = (0.0, 0.0),
        rules: tuple[PaceRule, ...] = (),
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.default_gap_s = default_gap_s
        self.rules = rules
        self.clock = clock
        self.sleep = sleep
        self.uniform = uniform
        # One set of queues per event loop: an asyncio.Lock belongs to its loop.
        self._turns: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _Turns]] = (
            weakref.WeakKeyDictionary()
        )

    @classmethod
    def from_chains(cls, chains: Chains) -> Pacer:
        return cls(chains.pacing_gap_s, chains.pacing_rules)

    def queue(self, url: str) -> tuple[str, tuple[float, float]]:
        """The queue a URL waits in and its gap. "" for no host."""
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        if not host:
            return "", (0.0, 0.0)
        for i, rule in enumerate(self.rules):
            if any(fnmatch.fnmatchcase(host, p) for p in rule.match):
                return f"rule:{i}", rule.gap_s
        return f"host:{host}", self.default_gap_s

    async def wait(self, url: str) -> float:
        """Wait until url may go out; seconds waited (0 when not paced)."""
        name, (low, high) = self.queue(url)
        if not name or high <= 0:
            return 0.0
        loop = asyncio.get_running_loop()
        queues = self._turns.setdefault(loop, {})
        turns = queues.setdefault(name, _Turns())
        began = self.clock()
        async with turns.lock:
            if turns.last_start is not None:
                due = turns.last_start + self.uniform(low, high)
                delay = due - self.clock()
                if delay > 0:
                    await self.sleep(delay)
            turns.last_start = self.clock()
        return turns.last_start - began
