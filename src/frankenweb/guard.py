"""The spending guard for paid and metered engines (plan: S2.3).

The runner asks allow() before any paid or metered engine call and reports the
call's cost with spent() once it is over (chains.Guard). This guard keeps a budget:

- [guard] day_credits: what a UTC day may spend without asking anyone.
- [guard] call_credits: what one call may be expected to cost. A call expected to
  cost more is denied without asking. A call with no estimate is counted at this
  cap (the worst case).
- Past the day budget, the guard asks the request's approver (RequestOpts.approver:
  the MCP elicitation of the calling session, so a person answers, never the calling
  model). It renders the question itself. No approver, a "no", an error or a strange
  answer: denied. [guard] ask = false never asks.

No [guard] table (or day_credits = 0): DenyAll, nothing paid ever runs.

Fail closed everywhere. allow() never raises: any error inside it is a denial.
allow() reserves the expected cost under a lock, so parallel calls cannot all pass
the same remaining budget; spent() turns the reservation into spend: the reply's
credits, or the reservation itself when the cost is unknown (the call raised).

Spend is kept per UTC day in a small SQLite ledger beside stats.sqlite, so a core
restart (every generation flip) does not reset the day. If the ledger cannot be
read, every paid call is denied; if a write fails, the spend still counts in memory.
"""

import asyncio
import datetime as dt
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .chains import Decision, DenyAll, Guard, GuardRequest

LOG = logging.getLogger("frankenweb.guard")
ASK_TIMEOUT_S = 300.0  # a question nobody answers is a "no"


@dataclass(frozen=True)
class Budget:
    day_credits: float
    call_credits: float
    ask: bool = True


class Ledger:
    """Credits spent per UTC day. 0700 folder, 0600 file; holds numbers only."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        os.chmod(path, 0o600)
        self._conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS spend (day TEXT PRIMARY KEY, credits REAL NOT NULL)"
        )
        self._conn.commit()
        self._lock = threading.Lock()

    def total(self, day: str) -> float:
        with self._lock:
            row = self._conn.execute("SELECT credits FROM spend WHERE day = ?", (day,)).fetchone()
        return float(row[0]) if row else 0.0

    def add(self, day: str, credits: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO spend VALUES (?, ?) "
                "ON CONFLICT(day) DO UPDATE SET credits = credits + excluded.credits",
                (day, credits),
            )
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def _finite(x: object) -> float | None:
    if isinstance(x, bool) or not isinstance(x, int | float):
        return None
    return float(x) if math.isfinite(x) else None


def question(req: GuardRequest, used: float, budget: Budget, estimate: float) -> str:
    """The spending question shown to the person. The figures come first: a client
    may show only the first lines until the prompt is expanded."""
    return (
        f"{used:g} of {budget.day_credits:g} credits used today (UTC); "
        f"this call may cost up to {estimate:g}.\n\n"
        f"Read 1 page with {req.engine_id} (the {req.step} step) for up to "
        f"{estimate:g} credits?\n{req.url}\n"
        "The free steps could not get it."
    )


class BudgetGuard:
    def __init__(
        self,
        budget: Budget,
        ledger: Ledger | None,
        clock: Callable[[], float] = time.time,
        ask_timeout_s: float = ASK_TIMEOUT_S,
    ) -> None:
        self.budget = budget
        self.ledger = ledger
        self.clock = clock
        self.ask_timeout_s = ask_timeout_s
        self._lock = asyncio.Lock()
        self._pending: dict[int, tuple[GuardRequest, float]] = {}
        self._day = ""
        self._spent = 0.0

    def _today(self) -> str:
        return dt.datetime.fromtimestamp(self.clock(), dt.UTC).strftime("%Y-%m-%d")

    def _spent_today(self) -> float:
        day = self._today()
        if day != self._day:
            if self.ledger is None:
                raise RuntimeError("no spend ledger")
            self._spent = self.ledger.total(day)
            self._day = day
        return self._spent

    def reserved(self) -> float:
        return sum(amount for _req, amount in self._pending.values())

    async def allow(self, req: GuardRequest) -> Decision:
        try:
            return await self._allow(req)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any guard failure is a "no"
            LOG.error("guard failed, call denied: %s", type(exc).__name__)
            return Decision(False, f"spending guard error ({type(exc).__name__})")

    async def _allow(self, req: GuardRequest) -> Decision:
        b = self.budget
        est = _finite(req.estimate)
        est = b.call_credits if est is None or est < 0 else est
        if est > b.call_credits:
            return Decision(
                False, f"expected cost {est:g} credits is over the per-call cap {b.call_credits:g}"
            )
        async with self._lock:  # one question at a time; parallel calls see the result
            used = self._spent_today() + self.reserved()
            if used + est > b.day_credits:
                why = f"day budget: {used:g} of {b.day_credits:g} credits used or reserved"
                if not b.ask:
                    return Decision(False, why)
                approver = req.opts.approver
                if approver is None:
                    return Decision(False, f"{why}; nobody to ask")
                try:
                    answer = await asyncio.wait_for(
                        approver(question(req, used, b, est)), self.ask_timeout_s
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - no answer is a "no"
                    return Decision(False, f"{why}; the question failed ({type(exc).__name__})")
                if not isinstance(answer, Decision) or answer.allowed is not True:
                    return Decision(False, f"{why}; not approved")
            self._pending[id(req)] = (req, est)
        return Decision(True, f"up to {est:g} credits")

    async def spent(self, req: GuardRequest, credits: float | None) -> None:
        try:
            self._settle(req, credits)
        except Exception as exc:  # noqa: BLE001 - never fail the runner after the call
            LOG.error("guard could not record spend: %s", type(exc).__name__)

    def _settle(self, req: GuardRequest, credits: float | None) -> None:
        entry = self._pending.pop(id(req), None)
        if entry is None:
            # A call that was never allowed: a runner bug. Count the worst case.
            LOG.error("spent() without allow() for engine %s", req.engine_id)
            reserved = self.budget.call_credits
        else:
            reserved = entry[1]
        got = _finite(credits)
        if credits is None or got is None:
            amount = reserved  # unknown cost: the reservation counts as spent
        else:
            amount = max(got, 0.0)
        self._spent_today()
        self._spent += amount
        if self.ledger is not None and amount:
            try:
                self.ledger.add(self._day, amount)
            except Exception as exc:  # noqa: BLE001 - memory still counts it
                LOG.error("spend ledger write failed: %s", type(exc).__name__)


def make_guard(budget: Budget | None, ledger_path: Path | None) -> Guard:
    """The guard for a core: DenyAll unless a day budget is configured."""
    if budget is None or budget.day_credits <= 0 or budget.call_credits <= 0:
        return DenyAll()
    try:
        ledger = Ledger(ledger_path) if ledger_path is not None else None
    except Exception as exc:  # noqa: BLE001 - no ledger, no spending
        LOG.error("spend ledger unusable, paid steps stay off: %s", type(exc).__name__)
        return DenyAll()
    if ledger is None:
        return DenyAll()
    return BudgetGuard(budget, ledger)
