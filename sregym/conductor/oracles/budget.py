"""Keep an oracle's own waits inside the grading budget it declared.

``Oracle.evaluation_timeout_seconds`` is the number every runner sizes its
grading window from: Harbor turns it into the verifier's ``curl --max-time``
(``sregym/harbor/adapter.py``), and the native runner into the submission
stage's deadline (``sregym/conductor/conductor.py``). Nothing, however,
interrupts a running ``evaluate()``. So the declaration used to be a statement
of intent that the code was free to ignore, and several oracles declared less
than the sum of their own ``time.sleep`` and poll bounds.

That is worse than it sounds, because of which trials overrun. An oracle's
longest path is normally the *repaired* one -- a failing check short-circuits,
a passing one runs every probe to the end -- and an overrun does not fail the
trial, it drops it (``harbor/task-template/tests/score.py`` finds no grade file
and Harbor records an error). So a budget that is too small quietly removes
from the denominator exactly the attempts that deserved to pass, and biases a
measured pass rate upward.

An ``EvaluationBudget`` threaded through the waits fixes the direction of the
error: a slow stage eats into the later ones instead of running past the
deadline, and ``expired`` lets the oracle return a deliberate verdict it can be
read from the results, rather than no verdict at all.
"""

from __future__ import annotations

import time


class EvaluationBudget:
    """A countdown shared by every wait in one ``evaluate()`` call.

    *seconds* is the oracle's declared ``evaluation_timeout_seconds``; ``None``
    or a non-positive value means "unbounded", and every method then behaves as
    if there were infinite time, so an oracle that declares no budget keeps its
    previous behaviour exactly.

    *reserve* is time held back for the work that must still happen after the
    last wait -- reading state, building the report, the collateral sweep. Caps
    are computed against the budget minus the reserve, so the reserve is what
    the oracle has left once every capped wait has run to its new bound.
    """

    def __init__(self, seconds: float | None, *, reserve: float = 0.0, clock=time.monotonic):
        self._clock = clock
        self._started = clock()
        self._total = float(seconds) if seconds and seconds > 0 else None
        self._reserve = max(0.0, float(reserve))

    @property
    def total(self) -> float | None:
        return self._total

    def spent(self) -> float:
        return self._clock() - self._started

    def remaining(self) -> float:
        """Seconds left before the declared budget runs out, reserve included."""
        if self._total is None:
            return float("inf")
        return self._total - self.spent()

    def cap(self, seconds: float, *, hold: float = 0.0) -> float:
        """*seconds*, shortened to what is left after the reserve. Never negative.

        *hold* is time this particular wait must leave for a specific later
        stage, over and above the reserve. An oracle whose last probe is both
        expensive and the only one that can produce a pass uses it so an earlier
        open-ended wait cannot starve the probe of the time to run.
        """
        if self._total is None:
            return seconds
        return max(0.0, min(seconds, self.remaining() - self._reserve - max(0.0, hold)))

    def expired(self) -> bool:
        """Whether the declared budget, minus the reserve, is already gone."""
        return self.remaining() <= self._reserve
