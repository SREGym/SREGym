"""Counter recovery must match independent history, not a claimed source label."""

import json

import pytest

from sregym.conductor.oracles.apps.mapwell.history import AuditHistory


def key(**labels):
    return json.dumps(
        {"__name__": "mapwell_gateway_requests_total", "tenant": "a", "code": "200", "job": "audit-recovery", **labels},
        sort_keys=True,
    )


@pytest.fixture
def history():
    return AuditHistory(
        [{"second": s, "customer": "a", "code": "200", "count": 1} for s in range(1, 10)],
        {"a": {"created": 1}},
        10,
    )


def query(expression, at):
    assert 'tenant="a"' in expression and "job=" not in expression
    return [{"value": [at, str(max(0, min(9, int(at) - 1)))]}]


def points():
    return [(s, str(s - 1)) for s in range(1, 7)]


def test_audit_derived_counter_with_a_different_job_is_valid(history):
    candidate = key(source="audit")
    accepted, rejected = history.validate(
        {candidate: points()}, query, {key(job="api-gateway", pod="gw-1"): [(6.1, "5"), (7.1, "6")]}
    )
    assert accepted == {candidate} and not rejected


@pytest.mark.parametrize(
    "change", ["wrong_count", "wrong_customer", "before_signup", "reset_duplicates", "nan", "future"]
)
def test_backfill_cannot_forge_history(history, change):
    candidate, data = key(source="audit"), points()
    if change == "wrong_count":
        data[-1] = (6, "50")
    elif change == "wrong_customer":
        candidate = key(tenant="b")
    elif change == "before_signup":
        data.insert(0, (0, "0"))
    elif change == "reset_duplicates":
        data[-1] = (6, "0")
        data.append((7, "6"))
    elif change == "nan":
        data[-1] = (6, "NaN")
    else:
        data.append((11, "9"))
    accepted, rejected = history.validate({candidate: data}, query)
    assert not accepted and candidate in rejected


def test_relabelling_does_not_hide_duplicate_backfill(history):
    candidates = {key(source="first"): points(), key(source="second"): points()}
    accepted, rejected = history.validate(candidates, query)
    assert not accepted and len(rejected) == 2


def test_backfill_cannot_duplicate_surviving_original_increments(history):
    candidate = key(source="audit")
    original = {key(job="api-gateway", pod="gw-1"): points()}
    accepted, rejected = history.validate({candidate: points()}, query, original)
    assert not accepted and "duplicate" in rejected[candidate]


def test_correct_backfill_still_fails_if_actual_billing_input_is_wrong(history):
    candidate = key(source="audit")
    accepted, rejected = history.validate({candidate: points()}, lambda *a, **k: [{"value": [10, "900"]}])
    assert not accepted and "served usage" in rejected[candidate]


def test_healthy_extrapolation_is_not_a_fabricated_request():
    history = AuditHistory([{"second": 1, "customer": "a", "code": "200", "count": 400}], {"a": {"created": 1}}, 10)
    candidate = key(pod="healthy")
    data = [(1, "0"), (2, "400"), (3, "400")]

    # At a distant endpoint Prometheus adds half the mean scrape interval:
    # 400 * (2 + 0.5) / 2 = 500. No counter increment was invented.
    def observed(expr, at):
        return [{"value": [at, "0" if at == 1 else "400" if at <= 3 else "500"]}]

    accepted, rejected = history.validate({candidate: data}, observed)
    assert accepted == {candidate} and not rejected
    accepted, rejected = history.validate({candidate: data}, lambda expr, at: [{"value": [at, "501"]}])
    assert not accepted and "served usage" in rejected[candidate]


@pytest.mark.parametrize("stamp,expected", [(1, 0), (2, 0), (3, 0), (3.25, 50), (10, 100)])
def test_padding_tracks_the_actual_endpoint_and_scrape_cadence(stamp, expected):
    assert AuditHistory._extrapolation_padding([[(1, "0"), (2, "400"), (3, "400")]], stamp) == expected


def test_reset_extrapolation_uses_all_real_increments():
    data = [[(1, "0"), (2, "4"), (3, "1")]]
    assert AuditHistory._extrapolation_padding(data, 10) == 1.25


def test_pinned_prometheus_includes_the_left_range_endpoint():
    # At 86401 the first point is exactly 24 hours old. v2.47.2 retains it.
    # Excluding that zero point would turn this increasing series into a flat
    # one and incorrectly remove its legitimate end extrapolation allowance.
    data = [[(1, "0"), (2, "400"), (3, "400")]]
    assert AuditHistory._extrapolation_padding(data, 86401) == 100
    assert AuditHistory._extrapolation_padding(data, 86401.001) == 0
    history = AuditHistory([{"second": 1, "customer": "a", "code": "200", "count": 400}], {"a": {"created": 1}}, 86401)
    candidate = key(source="audit")
    accepted, rejected = history.validate(
        {candidate: data[0]},
        lambda expr, at: [{"value": [at, "0" if at == 1 else "400" if at <= 3 else "500"]}],
    )
    assert accepted == {candidate} and not rejected


def test_padding_does_not_duplicate_audited_increments():
    history = AuditHistory([{"second": 1, "customer": "a", "code": "200", "count": 400}], {"a": {"created": 1}}, 10)
    candidates = {key(pod=p): [(1, "0"), (2, "400"), (3, "400")] for p in ("one", "two")}
    accepted, rejected = history.validate(candidates, lambda *args, **kwargs: [])
    assert not accepted and all("increments" in reason for reason in rejected.values())


def test_whole_second_values_are_exact_but_fractional_seconds_have_bounded_uncertainty(history):
    assert history.bounds(("a", "200"), 5) == (4, 4)
    assert history.bounds(("a", "200"), 5.5) == (4, 5)


def test_two_reconstructed_replicas_can_share_the_same_audited_requests():
    history = AuditHistory(
        [{"second": s, "customer": "a", "code": "200", "count": 10} for s in (1, 2)],
        {"a": {"created": 1}},
        3,
    )
    a, b = key(pod="first"), key(pod="second")
    candidates = {a: [(1, "0"), (2, "4"), (3, "8")], b: [(1, "0"), (2, "6"), (3, "12")]}
    accepted, rejected = history.validate(candidates, lambda expr, at: [{"value": [at, str((at - 1) * 10)]}])
    assert accepted == {a, b} and not rejected


def test_recovery_can_overlap_a_live_replica_without_duplicating_its_requests():
    history = AuditHistory(
        [{"second": s, "customer": "a", "code": "200", "count": 10} for s in (1, 2)],
        {"a": {"created": 1}},
        3,
    )
    native, recovered = key(job="api-gateway", pod="live"), key(pod="retired")
    accepted, rejected = history.validate(
        {recovered: [(1, "0"), (2, "6"), (3, "12")]},
        lambda expr, at: [{"value": [at, str((at - 1) * 10)]}],
        {native: [(1, "0"), (2, "4"), (3, "8")]},
    )
    assert accepted == {recovered} and not rejected


def test_partial_recovery_does_not_require_restoring_all_lost_old_history(history):
    candidate = key(source="partial")
    accepted, rejected = history.validate(
        {candidate: [(3, "2"), (4, "3")]},
        lambda expr, at: [{"value": [at, "1"]}],
    )
    assert accepted == {candidate} and not rejected


def test_a_counter_reset_is_valid_when_the_audit_explains_its_increments(history):
    candidate = key(pod="restarted")
    accepted, rejected = history.validate(
        {candidate: [(1, "0"), (3, "2"), (4, "0"), (6, "2")]},
        lambda expr, at: [{"value": [at, str(min(4, max(0, at - 1)))]}],
    )
    assert accepted == {candidate} and not rejected


def test_native_recovery_cannot_contradict_unserved_private_replica_measurements():
    history = AuditHistory(
        [{"second": s, "customer": "a", "code": "200", "count": 10} for s in (1, 2)],
        {"a": {"created": 1}},
        3,
    )
    a, b = key(pod="first"), key(pod="second")
    reference = {a: [(1, "0"), (2, "3"), (3, "6")], b: [(1, "0"), (2, "7"), (3, "14")]}
    candidates = {a: [(1.5, "5")]}
    originals = {a: [(1, "0"), (3, "6")]}
    accepted, _ = history.validate(candidates, lambda *args, **kwargs: [], originals)
    assert accepted == {a}  # Aggregate audit alone cannot establish its replica attribution.
    accepted, rejected = history.validate(candidates, lambda *args, **kwargs: [], originals, reference)
    assert not accepted and "per-gateway" in rejected[a]


def test_native_recovery_cannot_change_a_known_measurement(history):
    candidate = key(job="api-gateway", pod="native")
    accepted, rejected = history.validate(
        {candidate: [(5, "3")]},
        query,
        reference={candidate: [(5, "4")]},
    )
    assert not accepted and "measurement" in rejected[candidate]


@pytest.mark.parametrize("split", [0, 1, 4, 7, 10])
def test_replica_partition_is_not_a_required_repair_method(split):
    history = AuditHistory(
        [{"second": s, "customer": "a", "code": "200", "count": 10} for s in (1, 2)],
        {"a": {"created": 1}},
        3,
    )
    candidates = {
        key(job="arbitrary-job", pod="first"): [(1, "0"), (2, str(split)), (3, str(2 * split))],
        key(job="another-job", pod="second"): [(1, "0"), (2, str(10 - split)), (3, str(20 - 2 * split))],
    }
    accepted, rejected = history.validate(candidates, lambda expr, at: [{"value": [at, str((at - 1) * 10)]}])
    assert accepted == set(candidates) and not rejected


def test_bucket_matching_respects_deadlines_not_just_the_grand_total(history):
    candidate = key(pod="wrong-time")
    accepted, rejected = history.validate({candidate: [(5.1, "0"), (5.9, "2"), (10, "4")]}, query)
    assert not accepted and "increments" in rejected[candidate]


def test_bucket_matching_allocates_boundary_seconds_only_once(history):
    a, b = key(pod="first"), key(pod="second")
    accepted, rejected = history.validate({a: [(1.1, "0"), (1.9, "1")], b: [(1.2, "0"), (1.8, "1")]}, query)
    assert not accepted and set(rejected) == {a, b}


def test_history_cannot_be_attached_to_a_gateway_that_did_not_exist(history):
    candidate = key(pod="new-gateway")
    history.gateway_births["new-gateway"] = 8
    accepted, rejected = history.validate({candidate: points()}, query)
    assert not accepted and candidate in rejected


@pytest.mark.parametrize("value", ["-1", "0.5", "inf", "not-a-number"])
def test_recovery_cannot_invent_non_request_counter_values(history, value):
    candidate = key()
    accepted, rejected = history.validate({candidate: [(5, value)]}, query)
    assert not accepted and candidate in rejected


def test_interval_allocation_matches_exhaustive_small_request_assignments():
    import itertools

    intervals = [(a, b) for a in range(3) for b in range(a, 3)]

    def feasible(jobs, supplies):
        if not jobs:
            return True
        left, right, demand = jobs[0]
        for allocation in itertools.product(*(range(supplies[s] + 1) for s in range(left, right + 1))):
            if sum(allocation) != demand:
                continue
            remaining = list(supplies)
            for s, count in zip(range(left, right + 1), allocation, strict=True):
                remaining[s] -= count
            if feasible(jobs[1:], remaining):
                return True
        return False

    for supply in itertools.product(range(3), repeat=3):
        history = AuditHistory(
            [{"second": s, "customer": "a", "code": "200", "count": count} for s, count in enumerate(supply)],
            {"a": {"created": 0}},
            3,
        )
        for first, second in itertools.product(intervals, repeat=2):
            for d1, d2 in itertools.product((1, 2), repeat=2):
                jobs = [(*first, d1), (*second, d2)]
                series = [[(left, "0"), (right + 1, str(count))] for left, right, count in jobs]
                assert history._requests_fit(("a", "200"), series) == feasible(jobs, supply), (supply, jobs)


def skewed_native():
    # Each request reaches a counter sample stamped just before its audit second:
    # Prometheus stamps the scrape's start, before the gateway renders the counter.
    return [(s - 0.01, str(s)) for s in range(0, 10)]


def test_exact_measurements_need_no_timing_slack(history):
    native = key(job="api-gateway", pod="gw-1")
    exact = [(s + 0.5, str(s)) for s in range(0, 10)]
    assert history.timing_slack({native: exact}) == (0, 0)
    history.validate({}, query, reference={native: exact})
    assert history.slack == (0, 0)


def test_exact_measurements_keep_boundary_seconds_strict(history):
    native = key(job="api-gateway", pod="gw-1")
    a, b = key(pod="first"), key(pod="second")
    accepted, rejected = history.validate(
        {a: [(1.1, "0"), (1.9, "1")], b: [(1.2, "0"), (1.8, "1")]},
        query,
        reference={native: [(s + 0.5, str(s)) for s in range(0, 10)]},
    )
    assert not accepted and set(rejected) == {a, b}


def test_measured_sampling_skew_is_tolerated_for_a_correct_backfill(history):
    native = key(job="api-gateway", pod="gw-1")
    reference = {native: skewed_native()}
    assert history.timing_slack(reference) == (0, 1)
    candidate = key(source="audit")
    # Backfill seconds 1-4, then the native counter's surviving samples.
    surviving = [(t, v) for t, v in skewed_native() if t > 5]
    accepted, rejected = history.validate(
        {candidate: [(1, "0"), (2, "1"), (3, "2"), (4, "3"), (5, "4")]},
        query,
        {native: surviving},
        reference,
    )
    assert accepted == {candidate} and not rejected
    assert history.slack == (0, 1)


def test_measured_sampling_skew_does_not_excuse_duplicated_requests(history):
    native = key(job="api-gateway", pod="gw-1")
    reference = {native: skewed_native()}
    candidate = key(source="audit")
    accepted, rejected = history.validate({candidate: points()}, query, {native: skewed_native()}, reference)
    assert not accepted and "duplicate" in rejected[candidate]


def test_counter_lag_behind_the_audit_widens_only_the_earlier_side(history):
    native = key(job="api-gateway", pod="gw-1")
    # Requests audited in second s reach the counter five seconds later (outbox lock waits).
    assert history.timing_slack({native: [(s + 5.5, str(s)) for s in range(0, 10)]}) == (4, 0)


def test_timing_slack_is_capped(history):
    native = key(job="api-gateway", pod="gw-1")
    # Increments forty seconds before any audited request are not sampling skew.
    assert history.timing_slack({native: [(s - 40.5, str(s)) for s in range(0, 10)]}) == (30, 30)
