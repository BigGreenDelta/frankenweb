import asyncio
import math
import os
import stat

import pytest

from frankenweb.chains import Decision, DenyAll, GuardRequest, RequestOpts
from frankenweb.guard import Budget, BudgetGuard, Ledger, make_guard, question

DAY = 1_765_540_800.0  # 2025-12-12T12:00:00Z


def req(estimate=None, approver=None, url="https://shop.example/p?q=1") -> GuardRequest:
    return GuardRequest(url, "paid", "cloud", "paid", estimate, RequestOpts(approver=approver))


def guard(tmp_path, day=10.0, call=4.0, ask=True, now=None, ledger=True) -> BudgetGuard:
    clock = (lambda: now[0]) if now else (lambda: DAY)
    led = Ledger(tmp_path / "data" / "spend.sqlite") if ledger else None
    return BudgetGuard(Budget(day, call, ask), led, clock=clock, ask_timeout_s=1)


def run(coro):
    return asyncio.run(coro)


class Approver:
    def __init__(self, answer):
        self.answer = answer
        self.asked: list[str] = []

    async def __call__(self, text: str):
        self.asked.append(text)
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer == "hang":
            await asyncio.sleep(5)
        return self.answer


def test_no_budget_is_deny_all(tmp_path):
    assert isinstance(make_guard(None, tmp_path / "s.sqlite"), DenyAll)
    assert isinstance(make_guard(Budget(0, 5), tmp_path / "s.sqlite"), DenyAll)
    assert isinstance(make_guard(Budget(5, 0), tmp_path / "s.sqlite"), DenyAll)
    assert isinstance(make_guard(Budget(5, 1), None), DenyAll)
    assert isinstance(make_guard(Budget(5, 1), tmp_path / "s.sqlite"), BudgetGuard)


def test_an_unusable_ledger_is_deny_all(tmp_path):
    (tmp_path / "dir.sqlite").mkdir()
    assert isinstance(make_guard(Budget(5, 1), tmp_path / "dir.sqlite"), DenyAll)


def test_within_the_day_budget_is_silent_and_counts(tmp_path):
    g = guard(tmp_path)
    ask = Approver(Decision(True))
    r = req(estimate=3, approver=ask)
    assert run(g.allow(r)).allowed
    run(g.spent(r, 2.0))
    assert ask.asked == [] and g._spent == 2.0
    assert g.ledger is not None and g.ledger.total("2025-12-12") == 2.0


def test_over_the_per_call_cap_is_denied_without_asking(tmp_path):
    g = guard(tmp_path, call=4)
    ask = Approver(Decision(True))
    d = run(g.allow(req(estimate=4.5, approver=ask)))
    assert not d.allowed and "per-call cap" in d.reason and ask.asked == []
    assert run(g.allow(req(estimate=4))).allowed  # the cap itself is allowed


def test_no_estimate_counts_the_per_call_cap(tmp_path):
    g = guard(tmp_path, day=10, call=4)
    a, b = req(), req()
    assert run(g.allow(a)).allowed and run(g.allow(b)).allowed
    assert g.reserved() == 8
    d = run(g.allow(req()))  # 8 + 4 > 10
    assert not d.allowed and "nobody to ask" in d.reason


@pytest.mark.parametrize("bad", [math.nan, math.inf, -1.0])
def test_a_strange_estimate_counts_the_cap(tmp_path, bad):
    g = guard(tmp_path, day=10, call=4)
    assert run(g.allow(req(estimate=bad))).allowed
    assert g.reserved() == 4


def test_past_the_budget_asks_the_approver(tmp_path):
    g = guard(tmp_path, day=5, call=4)
    first = req(estimate=4)
    assert run(g.allow(first)).allowed
    run(g.spent(first, 4.0))
    yes = Approver(Decision(True))
    r = req(estimate=2, approver=yes)
    assert run(g.allow(r)).allowed
    assert len(yes.asked) == 1
    text = yes.asked[0]
    assert text.startswith("4 of 5 credits used today")
    assert "https://shop.example/p?q=1" in text and "cloud" in text and "up to 2" in text


@pytest.mark.parametrize(
    "answer",
    [Decision(False, "no"), RuntimeError("boom"), "yes", True, None, "hang", Decision(1)],  # ty: ignore[invalid-argument-type]
)
def test_anything_but_a_clear_yes_is_no(tmp_path, answer):
    g = guard(tmp_path, day=1, call=4)
    d = run(g.allow(req(estimate=2, approver=Approver(answer))))
    assert not d.allowed and "day budget" in d.reason
    assert g.reserved() == 0


def test_ask_false_never_asks(tmp_path):
    g = guard(tmp_path, day=1, call=4, ask=False)
    ask = Approver(Decision(True))
    assert not run(g.allow(req(estimate=2, approver=ask))).allowed
    assert ask.asked == []


def test_parallel_calls_cannot_share_one_remaining_budget(tmp_path):
    g = guard(tmp_path, day=5, call=3)

    async def many():
        return await asyncio.gather(*(g.allow(req(estimate=2)) for _ in range(5)))

    got = run(many())
    assert sum(d.allowed for d in got) == 2


def test_unknown_cost_keeps_the_reservation_as_spent(tmp_path):
    g = guard(tmp_path, day=10, call=4)
    r = req(estimate=3)
    run(g.allow(r))
    run(g.spent(r, None))
    assert g._spent == 3 and g.reserved() == 0
    r2 = req(estimate=3)
    run(g.allow(r2))
    run(g.spent(r2, math.nan))
    assert g._spent == 6


def test_reported_credits_replace_the_reservation(tmp_path):
    g = guard(tmp_path, day=10, call=4)
    r = req(estimate=4)
    run(g.allow(r))
    run(g.spent(r, 0.0))  # a refused page that cost nothing
    assert g._spent == 0 and g.reserved() == 0
    r = req(estimate=1)
    run(g.allow(r))
    run(g.spent(r, 6.0))  # more than expected: the real figure counts
    assert g._spent == 6


def test_spent_without_allow_counts_the_cap_and_logs(tmp_path, caplog):
    g = guard(tmp_path, day=10, call=4)
    run(g.spent(req(), None))
    assert g._spent == 4
    assert "spent() without allow()" in caplog.text


def test_the_day_survives_a_restart_and_resets_at_midnight_utc(tmp_path):
    now = [DAY]
    g = guard(tmp_path, day=5, call=4, now=now)
    r = req(estimate=4)
    run(g.allow(r))
    run(g.spent(r, 4.0))
    g2 = guard(tmp_path, day=5, call=4, now=now)  # a new core process
    assert not run(g2.allow(req(estimate=2))).allowed
    now[0] += 12 * 3600  # next UTC day
    assert run(g2.allow(req(estimate=2))).allowed


def test_no_ledger_denies(tmp_path):
    g = guard(tmp_path, ledger=False)
    d = run(g.allow(req(estimate=1)))
    assert not d.allowed and "guard error" in d.reason


def test_a_ledger_read_error_denies(tmp_path):
    g = guard(tmp_path)
    assert g.ledger is not None
    g.ledger.close()
    d = run(g.allow(req(estimate=1)))
    assert not d.allowed and "guard error" in d.reason


def test_a_ledger_write_error_still_counts_in_memory(tmp_path):
    g = guard(tmp_path, day=5, call=4)
    r = req(estimate=4)
    run(g.allow(r))
    assert g.ledger is not None
    g.ledger.close()
    run(g.spent(r, 4.0))
    assert g._spent == 4
    assert not run(g.allow(req(estimate=2))).allowed


def test_ledger_modes(tmp_path):
    Ledger(tmp_path / "d" / "spend.sqlite")
    assert stat.S_IMODE(os.stat(tmp_path / "d").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(tmp_path / "d" / "spend.sqlite").st_mode) == 0o600


def test_question_puts_the_figures_first():
    text = question(req(estimate=2), 3, Budget(5, 4), 2)
    assert text.splitlines()[0] == "3 of 5 credits used today (UTC); this call may cost up to 2."
