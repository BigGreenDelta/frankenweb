import asyncio
import math
import os
import sqlite3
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
    [Decision(False, "no"), RuntimeError("boom"), "yes", True, None, Decision(1)],  # ty: ignore[invalid-argument-type]
)
def test_anything_but_a_clear_yes_is_no(tmp_path, answer):
    g = guard(tmp_path, day=1, call=4)
    d = run(g.allow(req(estimate=2, approver=Approver(answer))))
    assert not d.allowed and "day budget" in d.reason
    assert g.reserved() == 0


def test_a_hanging_approver_times_out_and_denies(tmp_path):
    g = guard(tmp_path, day=1, call=4)
    ask = Approver("hang")

    async def check():
        return await asyncio.wait_for(g.allow(req(estimate=2, approver=ask)), timeout=2)

    d = run(check())
    assert ask.asked and not d.allowed and "TimeoutError" in d.reason
    assert g.reserved() == 0


def test_negative_credits_cannot_refund_a_previous_call(tmp_path):
    g = guard(tmp_path)
    first, second = req(), req()
    assert run(g.allow(first)).allowed
    run(g.spent(first, 3))
    assert run(g.allow(second)).allowed
    run(g.spent(second, -50))
    assert g.ledger is not None
    assert g._spent == g.ledger.total("2025-12-12") == 3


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
    assert g._spent_today() == 4
    assert g.ledger is not None and g.ledger.total("2025-12-12") == 4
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


class FlakyLedger(Ledger):
    """A ledger whose writes fail while .broken is set."""

    broken = False

    def add(self, day: str, credits: float, *, pending: int = 0) -> None:
        if self.broken:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        super().add(day, credits, pending=pending)


def test_an_allowed_call_is_on_disk_before_it_runs(tmp_path):
    g = guard(tmp_path, day=10, call=4)
    r = req(estimate=3)
    assert run(g.allow(r)).allowed
    # the core dies during the call: a new core sees the reservation
    g2 = guard(tmp_path, day=10, call=4)
    assert g2._spent_today() == 3


def test_a_failed_write_ahead_denies(tmp_path):
    led = FlakyLedger(tmp_path / "data" / "spend.sqlite")
    g = BudgetGuard(Budget(10, 4), led, clock=lambda: DAY)
    led.broken = True
    d = run(g.allow(req(estimate=1)))
    assert not d.allowed and "not writable" in d.reason
    assert g.reserved() == 0 and g._spent == 0


def test_a_failed_correction_latches_until_the_ledger_takes_it(tmp_path):
    led = FlakyLedger(tmp_path / "data" / "spend.sqlite")
    g = BudgetGuard(Budget(10, 4), led, clock=lambda: DAY)
    r = req(estimate=1)
    assert run(g.allow(r)).allowed
    led.broken = True
    run(g.spent(r, 3.0))  # 2 more than reserved, and the ledger misses it
    assert g._spent == 3 and led.total("2025-12-12") == 1
    d = run(g.allow(req(estimate=1)))
    assert not d.allowed and "not writable" in d.reason
    # The estimate is too small. A restart must still deny, even with an approver.
    restarted = guard(tmp_path)
    denied = run(restarted.allow(req(estimate=1, approver=Approver(Decision(True)))))
    assert not denied.allowed and "unsettled" in denied.reason
    led.broken = False
    assert run(g.allow(req(estimate=1))).allowed
    assert led.total("2025-12-12") == 4  # 3 spent + 1 reserved


def test_unresolved_reservations_block_only_the_affected_utc_day(tmp_path):
    now = [DAY]
    g = guard(tmp_path, now=now)
    assert run(g.allow(req(estimate=1))).allowed
    restarted = guard(tmp_path, now=now)
    assert not run(restarted.allow(req(estimate=1))).allowed
    now[0] += 86400
    assert run(restarted.allow(req(estimate=1))).allowed


def test_a_read_only_data_folder_never_overspends_across_a_restart(tmp_path):
    folder = tmp_path / "d"
    path = folder / "spend.sqlite"

    async def spend(g):
        out = []
        for _ in range(3):
            r = req(estimate=5)
            d = await g.allow(r)
            out.append(d.allowed)
            if d.allowed:
                await g.spent(r, 5.0)
        return out

    g1 = BudgetGuard(Budget(10, 5), Ledger(path), clock=lambda: DAY)
    os.chmod(folder, 0o500)  # the volume turns read-only after start
    try:
        first = run(spend(g1))
        # a guard started now cannot write its ledger: DenyAll
        assert isinstance(make_guard(Budget(10, 5), path), DenyAll)
    finally:
        os.chmod(folder, 0o700)
    g2 = BudgetGuard(Budget(10, 5), Ledger(path), clock=lambda: DAY)  # restart
    second = run(spend(g2))
    assert first == [False, False, False]
    assert sum(first) + sum(second) == 2  # 10 credits on a 10-credit day, not 20


def test_spend_across_midnight_stays_on_the_day_it_was_allowed(tmp_path):
    now = [DAY - 12 * 3600 + 86399]  # 2025-12-12T23:59:59Z
    g = guard(tmp_path, day=10, call=5, now=now)
    led = g.ledger
    assert led is not None
    r = req(estimate=5)
    assert run(g.allow(r)).allowed
    now[0] += 2  # midnight passes during the call

    def broken(day):
        raise sqlite3.DatabaseError("corrupt")

    led.total = broken
    run(g.spent(r, 5.0))
    del led.total
    assert led.total("2025-12-12") == 5
    assert led.total("2025-12-13") == 0


def test_ledger_modes(tmp_path):
    Ledger(tmp_path / "d" / "spend.sqlite")
    assert stat.S_IMODE(os.stat(tmp_path / "d").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(tmp_path / "d" / "spend.sqlite").st_mode) == 0o600


def test_question_puts_the_figures_first():
    text = question(req(estimate=2), 3, Budget(5, 4), 2)
    assert text.splitlines()[0] == "3 of 5 credits used today (UTC); this call may cost up to 2."


@pytest.mark.parametrize("scenario", ["broken", "recover", "decline", "foreign", "rollover"])
def test_approval_rechecks_spend_before_reserving(tmp_path, scenario: str) -> None:
    now = [DAY]
    ledger = FlakyLedger(tmp_path / "data" / "spend.sqlite")
    guard = BudgetGuard(Budget(5, 5), ledger, clock=lambda: now[0])
    first = req()
    questions: list[str] = []
    day = "2025-12-12"

    async def approve(text: str) -> Decision:
        questions.append(text)
        if len(questions) == 1:
            if scenario == "foreign":
                ledger.add(day, 0, pending=1)
            elif scenario == "rollover":
                now[0] += 86400
            else:
                ledger.broken = True
                await guard.spent(first, 7)
                assert ledger.total(day) == 5 and guard._unwritten
                ledger.broken = scenario == "broken"
            return Decision(True)
        assert len(questions) == 2 and ledger.total(day) == 7
        return Decision(scenario == "recover")

    assert run(guard.allow(first)).allowed
    second = req(approver=approve)
    answer = run(guard.allow(second))
    assert answer.allowed == (scenario in ("recover", "rollover"))
    assert questions[0].startswith("5 of 5")
    if scenario in ("recover", "decline"):
        assert len(questions) == 2 and questions[1].startswith("7 of 5")
        assert not guard._unwritten
        assert ledger.total(day) == (12 if answer.allowed else 7)
        assert ledger.outstanding(day) == int(answer.allowed)
    else:
        assert len(questions) == 1 and ledger.total(day) == 5
        if scenario == "rollover":
            assert ledger.total("2025-12-13") == 5
        else:
            assert ("unsettled" if scenario == "foreign" else "not writable") in answer.reason
