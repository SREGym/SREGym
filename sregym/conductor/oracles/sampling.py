"""Deciding whether a measured failure rate is evidence or noise.

A health band is a claim about a *rate*. A measurement window gives a *count*.
Comparing the count's point estimate against the band treats a 6-request sample
and a 2,850-request sample as equally informative, which they are not: at a 5%
ceiling the first fails on its first error, and whether an attempt passes then
depends on which driver one unlucky request landed in.

So a band is graded as a one-sided hypothesis test instead. The null is the
band itself -- "this driver's true failure rate is at the ceiling we tolerate"
-- and a check fails only when the window is unlikely enough under that null to
rule it out. The test is the exact binomial tail rather than a normal
approximation, because the counts that matter here are single digits.

Two properties make this the right shape for a grading gate:

* **One failure is never decisive.** ``P(X >= 1 | n, p)`` is at least ``p`` for
  every ``n``, so with a significance below the ceiling (0.05 here) a lone
  failed request cannot fail any driver at any sample size. That is a
  consequence of the test, not a special case someone has to remember.
* **A small sample still catches a broken driver.** Six failures out of six
  has probability 1.6e-8 under a 5% null, so a driver that is entirely down
  still fails on six requests. Low power is not the same as no power.

What the test cannot do is invent information. A six-request window cannot
distinguish a 30% failure rate from a 5% one, and :func:`binomial_evidence`
says so in ``detectable_rate`` rather than guessing -- the number belongs in
the run log, where someone reading a passing check can see what it could and
could not have caught.
"""

from __future__ import annotations

import math

__all__ = ["binomial_evidence"]


def _upper_tails(trials: int, rate: float) -> list[float]:
    """``result[k] = P(X >= k)`` for ``X ~ Binomial(trials, rate)``, k in 0..trials+1.

    Summed from the top so the small tails that decide a verdict accumulate
    before the large terms that would swamp them.
    """
    log_rate = math.log(rate)
    log_rest = math.log1p(-rate)
    log_trials = math.lgamma(trials + 1)
    tails = [0.0] * (trials + 2)
    total = 0.0
    for count in range(trials, -1, -1):
        log_term = (
            log_trials
            - math.lgamma(count + 1)
            - math.lgamma(trials - count + 1)
            + count * log_rate
            + (trials - count) * log_rest
        )
        total += math.exp(log_term)
        tails[count] = min(1.0, total)
    return tails


def binomial_evidence(failures: int, trials: int, rate: float, significance: float) -> dict:
    """Weigh *failures* out of *trials* against a tolerated *rate*.

    ``decisive`` is the verdict: True when the window rules out the null that
    the true rate is at most *rate*, at the one-sided level *significance*.

    The rest is the reasoning, recorded for the run log:

    ``p_value``
        ``P(X >= failures)`` under the null. Exact, not approximated.
    ``min_failures``
        The smallest failure count this many trials could ever reject, or
        None when no count could -- the window's power, as a count.
    ``detectable_rate``
        The same number as a rate. A driver whose ``detectable_rate`` is 0.67
        is telling you the window can only catch it if two thirds of its
        requests fail; that is a fact about the sample, not about the app.
    """
    trials = int(trials)
    failures = int(failures)
    evidence: dict = {
        "failures": failures,
        "trials": trials,
        "rate": rate,
        "significance": significance,
        "p_value": 1.0,
        "min_failures": None,
        "detectable_rate": None,
        "decisive": False,
    }
    if trials <= 0 or failures < 0:
        # No arrivals is no evidence. The caller decides whether an empty
        # window is itself a finding; it is not one this test can make.
        return evidence
    if rate >= 1.0:
        return evidence
    if rate <= 0.0:
        # Nothing is tolerated, so any failure is decisive and one suffices.
        evidence.update(
            p_value=0.0 if failures else 1.0,
            min_failures=1,
            detectable_rate=1.0 / trials,
            decisive=bool(failures),
        )
        return evidence

    tails = _upper_tails(trials, rate)
    evidence["p_value"] = tails[failures] if failures <= trials else 0.0
    for count in range(trials + 1):
        if tails[count] < significance:
            evidence["min_failures"] = count
            evidence["detectable_rate"] = count / trials
            break
    evidence["decisive"] = evidence["p_value"] < significance
    return evidence
