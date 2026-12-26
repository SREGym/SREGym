"""The evidence test behind every health band (``oracles/sampling.py``)."""

import pytest

from sregym.conductor.oracles.sampling import binomial_evidence

# The level LoadgenHealthOracle spends on a thirteen-driver slack-spine window:
# a 1% budget for the whole attempt, split over thirteen drivers and the two
# aggregate checks.
ALPHA = 0.01 / 15


def test_one_failure_is_never_decisive_at_any_sample_size():
    """The property the gate rests on, checked over the whole range.

    ``P(X >= 1 | n, p)`` is at least ``p`` for every ``n``, so against a 5%
    ceiling a lone failed request cannot fail a driver however few requests it
    offered. This is what made attempt 1 and attempt 2 of
    ``calico_route_reflector_label_drift_slack_spine`` disagree.
    """
    for trials in (1, 2, 6, 25, 100, 1000, 2849):
        evidence = binomial_evidence(1, trials, 0.05, ALPHA)
        assert evidence["decisive"] is False, (trials, evidence)
        assert evidence["p_value"] >= 0.05


def test_a_rare_driver_that_is_entirely_broken_still_fails():
    """Low power is not no power: six failures out of six is decisive."""
    assert binomial_evidence(6, 6, 0.05, ALPHA)["decisive"] is True
    assert binomial_evidence(4, 6, 0.05, ALPHA)["decisive"] is True


def test_a_broad_failure_rate_fails_on_a_large_sample():
    assert binomial_evidence(200, 1443, 0.05, ALPHA)["decisive"] is True
    assert binomial_evidence(30, 100, 0.05, ALPHA)["decisive"] is True


def test_large_samples_keep_the_band_tight():
    """Sampling slack shrinks as the window grows; it does not become a licence.

    On the ~2,850-request windows these ports measure, the gate still fires
    just above the 5% band rather than anywhere near it.
    """
    evidence = binomial_evidence(1, 2849, 0.05, ALPHA)
    assert evidence["detectable_rate"] == pytest.approx(0.0639, abs=0.001)


def test_power_is_reported_rather_than_implied():
    """A six-request window says what it could have caught."""
    evidence = binomial_evidence(1, 6, 0.05, ALPHA)
    assert evidence["min_failures"] == 4
    assert evidence["detectable_rate"] == pytest.approx(2 / 3)
    # A single request can never reject anything, and says so.
    assert binomial_evidence(1, 1, 0.05, ALPHA)["min_failures"] is None


def test_an_empty_window_is_no_evidence():
    evidence = binomial_evidence(0, 0, 0.05, ALPHA)
    assert evidence["decisive"] is False
    assert evidence["min_failures"] is None


def test_the_tail_is_the_exact_binomial():
    # P(X >= 1 | 6, 0.05) = 1 - 0.95**6
    assert binomial_evidence(1, 6, 0.05, ALPHA)["p_value"] == pytest.approx(1 - 0.95**6)
    # P(X >= 6 | 6, 0.05) = 0.05**6
    assert binomial_evidence(6, 6, 0.05, ALPHA)["p_value"] == pytest.approx(0.05**6)
    # The whole distribution is accounted for.
    assert binomial_evidence(0, 40, 0.05, ALPHA)["p_value"] == pytest.approx(1.0)


def test_a_zero_tolerance_band_makes_one_failure_decisive():
    """Guard the degenerate band: tolerate nothing and one miss is proof."""
    evidence = binomial_evidence(1, 10, 0.0, ALPHA)
    assert evidence["decisive"] is True
    assert binomial_evidence(0, 10, 0.0, ALPHA)["decisive"] is False
