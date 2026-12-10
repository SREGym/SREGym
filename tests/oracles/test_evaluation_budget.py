"""An oracle's declared grading budget has to bound its own waits.

An overrun does not fail a Harbor trial, it drops it, and the longest path
through an oracle is normally the repaired one -- so an unbounded wait removes
passing attempts from the denominator.
"""

from sregym.conductor.oracles.budget import EvaluationBudget


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_an_undeclared_budget_leaves_every_wait_untouched():
    budget = EvaluationBudget(None, clock=FakeClock())
    assert budget.cap(600) == 600
    assert budget.remaining() == float("inf")
    assert not budget.expired()


def test_a_non_positive_budget_is_treated_as_undeclared():
    assert EvaluationBudget(0, clock=FakeClock()).cap(600) == 600


def test_a_wait_shorter_than_the_remaining_budget_is_untouched():
    budget = EvaluationBudget(1000, clock=FakeClock())
    assert budget.cap(240) == 240


def test_a_slow_stage_shortens_the_later_waits_instead_of_overrunning():
    clock = FakeClock()
    budget = EvaluationBudget(1000, clock=clock)
    clock.advance(800)
    assert budget.cap(600) == 200


def test_the_reserve_is_held_back_for_the_work_after_the_last_wait():
    clock = FakeClock()
    budget = EvaluationBudget(1000, reserve=300, clock=clock)
    clock.advance(500)
    assert budget.cap(600) == 200


def test_a_cap_never_goes_negative():
    clock = FakeClock()
    budget = EvaluationBudget(100, clock=clock)
    clock.advance(500)
    assert budget.cap(600) == 0


def test_expired_fires_once_the_reserve_is_all_that_is_left():
    clock = FakeClock()
    budget = EvaluationBudget(1000, reserve=120, clock=clock)
    clock.advance(879)
    assert not budget.expired()
    clock.advance(2)
    assert budget.expired()


def test_spent_counts_from_construction():
    clock = FakeClock()
    budget = EvaluationBudget(1000, clock=clock)
    clock.advance(42)
    assert budget.spent() == 42


def test_a_hold_keeps_time_for_a_later_stage_that_an_open_ended_wait_would_eat():
    clock = FakeClock()
    budget = EvaluationBudget(1000, reserve=100, clock=clock)
    assert budget.cap(900, hold=400) == 500
    clock.advance(600)
    assert budget.cap(900, hold=400) == 0
    # The held time is still there for the stage that reserved it.
    assert budget.cap(900) == 300


def test_a_hold_is_ignored_when_no_budget_was_declared():
    assert EvaluationBudget(None, clock=FakeClock()).cap(900, hold=400) == 900
