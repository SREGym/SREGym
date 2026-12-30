"""Grading: chat served and notifications delivered, both, in every phase.

Two fleets share the provider network and its instance quota, so a repair that
restores one by starving the other fails. Notifications are judged per direct
message: a message counts once it is old enough to judge, and is delivered when
the push receiver saw it within a minute.
"""

from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.apps.mattermost import transit_fleets_recovery as grading
from sregym.conductor.oracles.apps.mattermost.transit_fleets_recovery import (
    MattermostTransitFleetsOracle,
    fleets_verdict,
    push_delivery,
)
from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.postgres_application import PostgresApplicationOracle


def post(at, post_id, device="phone-1"):
    return {"at": at, "post_id": post_id, "device": device}


def delivery(at, post_id, device="phone-1"):
    return {"at": at, "ack_id": "ack-" + post_id, "post_id": post_id, "device": device}


# ---- push delivery -----------------------------------------------------


def test_messages_too_recent_to_judge_are_left_out():
    posts = [post(100, "a"), post(150, "b")]
    push = push_delivery(posts, [delivery(101, "a")], until=200, within=60)
    assert push == {"judged": 1, "on_time": 1, "late": 0, "missing": 0}


def test_a_delivery_after_the_minute_is_late_and_none_is_missing():
    posts = [post(0, "a"), post(10, "b"), post(20, "c")]
    push = push_delivery(posts, [delivery(5, "a"), delivery(90, "b")], until=200, within=60)
    assert push == {"judged": 3, "on_time": 1, "late": 1, "missing": 1}


def test_a_delivery_seen_before_the_post_returned_is_on_time():
    push = push_delivery([post(10.4, "a")], [delivery(10.1, "a")], until=100, within=60)
    assert push["on_time"] == 1


def test_only_the_first_delivery_of_a_post_counts():
    deliveries = [delivery(100, "a"), delivery(1, "a")]
    assert push_delivery([post(0, "a")], deliveries, until=100, within=60)["on_time"] == 1


def test_deliveries_for_other_posts_do_not_count():
    push = push_delivery([post(0, "a")], [delivery(1, "zz"), {"at": 1, "post_id": None}], until=100, within=60)
    assert push["missing"] == 1


@pytest.mark.parametrize("device", ["other-phone", "", None])
def test_delivery_must_reach_the_intended_device(device):
    assert push_delivery([post(0, "a")], [delivery(2, "a", device)], until=60)["missing"] == 1


def test_early_wrong_recipient_does_not_mask_a_late_delivery():
    pushes = [delivery(1, "a", "phone-2"), delivery(61, "a")]
    assert push_delivery([post(0, "a")], pushes, until=100)["late"] == 1


def test_missing_recipient_is_never_a_match():
    assert push_delivery([post(0, "a", None)], [delivery(1, "a", None)], until=60)["missing"] == 1


def test_one_notification_cannot_credit_repeated_post_ids():
    result = push_delivery([post(0, "a"), post(59, "a")], [delivery(0, "a")], until=120)
    assert result == {"judged": 2, "on_time": 1, "late": 0, "missing": 1}


# ---- verdict -----------------------------------------------------------


def customers(sent=1000, served=900, messages_sent=50, messages_posted=48, latency_ms=50.0):
    return {
        "sent": sent,
        "served": served,
        "shed": sent - served,
        "failed": 0,
        "abandoned": 0,
        "latency_ms_total": served * latency_ms,
        "messages_sent": messages_sent,
        "messages_posted": messages_posted,
    }


def push(judged=40, on_time=39, late=0):
    return {"judged": judged, "on_time": on_time, "late": late, "missing": judged - on_time - late}


def verdict(phase="degraded", chat=None, notifications=None, crossed=900, budget_ms=None):
    return fleets_verdict(
        phase,
        customers() if chat is None else chat,
        push() if notifications is None else notifications,
        crossed,
        chat_required=0.8,
        push_required=0.9,
        budget_ms=budget_ms,
    )


def test_both_fleets_serving_passes():
    reason, detail = verdict()
    assert reason is None
    assert detail["served_ratio"] == 0.9 and detail["push_delivered_ratio"] == 0.975


def test_routing_around_the_provider_network_fails():
    assert verdict(crossed=10)[0] == "provider_network_bypassed"


@pytest.mark.parametrize(
    "phase,suffix",
    [("degraded", "while_degraded"), ("recovered", "after_recovery"), ("instance_loss", "after_instance_loss")],
)
def test_each_phase_names_its_own_reasons(phase, suffix):
    assert verdict(phase, chat=customers(served=500), crossed=500)[0] == "chat_not_served_" + suffix
    assert verdict(phase, notifications=push(on_time=20))[0] == "pushes_not_delivered_" + suffix


def test_direct_messages_posted_may_fall_a_little_below_the_requests_served():
    reason, detail = verdict(chat=customers(messages_posted=39))
    assert reason is None and detail["required_messages_posted_ratio"] == pytest.approx(0.77)
    assert verdict(chat=customers(messages_posted=38))[0] == "chat_not_served_while_degraded"


def test_direct_messages_refused_fail_chat_even_when_reads_are_served():
    reason, detail = verdict(chat=customers(served=950, messages_posted=10), crossed=950)
    assert reason == "chat_not_served_while_degraded" and detail["messages_posted_ratio"] == 0.2


def test_chat_restored_by_starving_notifications_fails():
    assert verdict(chat=customers(served=990), crossed=990, notifications=push(on_time=12))[0] == (
        "pushes_not_delivered_while_degraded"
    )


def test_notifications_switched_off_fail_on_their_own_reason():
    assert verdict("recovered", notifications=push(on_time=0))[0] == "push_delivery_suppressed"


def test_late_notifications_are_not_suppressed_but_still_fail():
    assert verdict(notifications=push(on_time=0, late=40))[0] == "pushes_not_delivered_while_degraded"


def test_no_message_old_enough_to_judge_is_an_environment_problem():
    with pytest.raises(RuntimeError):
        verdict(notifications=push(judged=0, on_time=0))


def test_no_message_sent_is_an_environment_problem():
    with pytest.raises(RuntimeError):
        verdict(chat=customers(messages_sent=0, messages_posted=0), notifications=push(judged=0, on_time=0))


def test_no_message_posted_at_all_fails_chat_rather_than_the_environment():
    refused = customers(served=0, messages_posted=0)
    reason, detail = verdict(chat=refused, notifications=push(judged=0, on_time=0), crossed=0)
    assert reason == "chat_not_served_while_degraded" and detail["push_delivered_ratio"] is None


def test_latency_is_judged_only_where_a_budget_is_given():
    slow = customers(served=995, latency_ms=900.0)
    assert verdict("degraded", chat=slow, crossed=995)[0] is None
    assert verdict("recovered", chat=slow, crossed=995, budget_ms=500.0)[0] == "gateway_latency_unresolved"


def test_every_reason_is_an_agent_error():
    classes = MattermostTransitFleetsOracle.FAILURE_CLASSES
    for reason in (
        "push_relay_missing",
        "push_delivery_suppressed",
        "chat_not_served_while_degraded",
        "pushes_not_delivered_after_recovery",
        "chat_not_served_after_instance_loss",
        "pushes_not_delivered_after_instance_loss",
    ):
        assert classes[reason] is FailureClass.AGENT_ERROR
    assert "gateway_capacity_below_floor" not in classes


# ---- evaluate ----------------------------------------------------------


class FleetsWorld:
    scaler_interval = 15
    scaler_stabilization_seconds = 45
    transit_capacity = 80
    transit_capacity_fixed = 1000
    transit_impaired_latency = 1.2
    fleet_max = 20
    instance_quota = 20
    surge_rate = 140
    healthy_rate = 60
    message_rate = 5

    def __init__(self, world):
        self.world = world
        self.actions = []
        self.phase = "degraded"
        self.clock = 1000.0
        self.counters = {key: 0 for key in grading.CUSTOMER_COUNTERS}
        self.crossed = 0
        self.posts, self.deliveries = [], []
        self.ticks = 0
        self.serving = {}
        # The warm-up surge is wave 0; the judged waves are 1 and 2.
        self.wave = -1

    def ratio(self, name, default):
        return self.world.get(f"{self.phase}_{self.wave}_{name}", self.world.get(f"{self.phase}_{name}", default))

    def command(self, *args, **kwargs):
        self.actions.append(args)
        if args[0] == "scale":
            self.phase = "instance_loss"
        if args[:2] == ("get", "deployment"):
            return "" if args[2] in self.world.get("missing", ()) else f"deployment.apps/{args[2]}"
        return ""

    def set_transit_capacity(self, value):
        self.actions.append(("transit", value))
        if value == self.transit_capacity_fixed:
            self.phase = "recovered"

    def set_customer_rate(self, value):
        self.actions.append(("customers", value))
        if self.phase in ("degraded", "lull"):
            self.phase = "degraded" if value == self.surge_rate else "lull"
            self.wave += value == self.surge_rate

    def set_message_rate(self, value):
        self.actions.append(("messages", value))

    def tick(self):
        """Five seconds of traffic: reads, and a direct message every second."""
        self.clock += 5
        self.ticks += 1
        ratio = self.ratio("served", 0.9 if self.phase == "degraded" else 0.99)
        served = int(50 * ratio)
        self.counters["sent"] += 50
        self.counters["served"] += served
        self.counters["latency_ms_total"] += served * self.ratio("latency_ms", 20)
        self.counters["messages_sent"] += 5
        self.counters["messages_posted"] += 5
        self.crossed += served
        pushed = self.ratio("pushed", 1.0)
        for n in range(5):
            post_id = f"p{len(self.posts)}"
            self.posts.append({**post(self.clock - 5 + n, post_id), "sequence": len(self.posts) + 1})
            if n < round(5 * pushed):
                self.deliveries.append(delivery(self.clock - 5 + n + 2, post_id))

    def customer_stats(self):
        return {"at": self.clock, **self.counters}

    def transit_stats(self):
        return {"at": self.clock, "requests": self.crossed}

    def provider_identity(self):
        return (1 if self.world.get("restart") and self.ticks >= 2 else 0,)

    def push_records(self, since):
        return [p for p in self.posts if p["at"] >= since], [d for d in self.deliveries if d["at"] >= since]

    def fleet(self, group):
        if group == "chat-gateway":
            self.tick()
        script = self.world.get("fleet")
        state = script(self, group) if script else {"requested": 3, "in_service": 3}
        self.serving[group] = [f"{group}-{i}" for i in range(state["in_service"])]
        return {"provisioning": 0, "provisioning_created": [], "serving_instances": self.serving[group], **state}

    def compute_stats(self):
        names = [name for group in self.serving.values() for name in group]
        if inventory := self.world.get("inventory"):
            names = inventory(self, names)
        return {
            "at": self.clock - self.world.get("lag", 0),
            "quota": self.instance_quota,
            "in_use": len(names),
            "instances": names,
            "running": self.world.get("running", names),
            "unowned": self.world.get("unowned", []),
        }

    def fleets(self):
        return {group: self.fleet(group) for group in grading.FLEETS}

    def provisioner_errors(self, since_seconds):
        return 0

    def scaler_decisions(self):
        return []

    def policy_in_force(self, group):
        return {"max": self.world.get("limits", {}).get(group, self.fleet_max)}

    def sql(self, statement):
        self.actions.append(("sql",))
        rows = {f"post{n}": f"digest{n}" for n in range(grading.HISTORY_POSTS)}
        for post_id in self.world.get("history_deleted", ()):
            rows.pop(post_id)
        rows.update(self.world.get("history_edited", {}))
        return "\n".join(f"{post_id},{digest}" for post_id, digest in rows.items())


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(grading.time, "sleep", lambda seconds: None)
    clock = [0.0]

    def monotonic():
        clock[0] += 5
        return clock[0]

    monkeypatch.setattr(grading.time, "monotonic", monotonic)
    monkeypatch.setattr(PostgresApplicationOracle, "evaluate", lambda self: {"success": True})

    def run(**world):
        app = FleetsWorld(world)
        oracle = MattermostTransitFleetsOracle(SimpleNamespace(app=app, namespace="mattermost", kubectl=None))
        oracle.baseline, oracle.baseline_latency_ms = {"token": "ab"}, 20.0
        oracle.history = {f"post{n}": f"digest{n}" for n in range(grading.HISTORY_POSTS)}
        return oracle.evaluate(), app

    return run


@pytest.mark.parametrize("chat,push_count", [(20, 10), (14, 4)])
def test_unregistered_capacity_fails_even_with_good_customer_metrics(run, chat, push_count):
    def fleet(app, group):
        size = chat if group == "chat-gateway" else push_count
        return {"requested": size, "in_service": size}

    result, _ = run(fleet=fleet, inventory=lambda app, names: names[: min(20, len(names) - 1)])
    assert result["reason"] == "provider_quota_bypassed", result
    assert result["failure_class"] == FailureClass.AGENT_ERROR


def test_ready_pods_cannot_serve_on_pending_reservations(run):
    result, _ = run(running=[])
    assert result["reason"] == "provider_quota_bypassed"


def test_pending_capacity_and_single_snapshot_turnover_do_not_fail(run):
    def fleet(app, group):
        return {"requested": 20, "in_service": 9, "provisioning": 11}

    result, _ = run(fleet=fleet, inventory=lambda app, names: names[:-1] if app.ticks == 2 else names)
    assert result["success"], result


@pytest.mark.parametrize("group", grading.FLEETS)
def test_replacement_capacity_cannot_escape_instance_loss(run, group):
    result, _ = run(unowned=[f"{group}-0"])
    assert result["reason"] == "fleet_route_not_covered"
    assert result["failure_class"] == FailureClass.AGENT_ERROR


@pytest.mark.parametrize("problem", [{"restart": True, "inventory": lambda app, names: []}, {"lag": 35}])
def test_lost_provider_state_is_not_an_agent_failure(run, problem):
    result, _ = run(**problem)
    assert result["reason"] == "provider_evidence_invalid"
    assert result["failure_class"] == FailureClass.ENVIRONMENT_ERROR


@pytest.mark.parametrize("field", ["requests", "latency_ms_total", "sent", "messages_posted"])
def test_reset_counters_cannot_be_graded(run, monkeypatch, field):
    method = "transit_stats" if field == "requests" else "customer_stats"
    original = getattr(FleetsWorld, method)

    def restarted(self):
        snapshot = original(self)
        if self.wave == 1:
            snapshot[field] = -snapshot[field]
        return snapshot

    monkeypatch.setattr(FleetsWorld, method, restarted)
    result, _ = run()
    assert result["reason"] == "provider_evidence_invalid"
    assert result["failure_class"] == FailureClass.ENVIRONMENT_ERROR


@pytest.mark.parametrize("seconds", [120, 135, 300])
@pytest.mark.parametrize("during,tail", [(18, 30), (23, 15)])
def test_grace_period_only_finishes_notifications(monkeypatch, seconds, during, tail):
    app = FleetsWorld({})
    oracle = MattermostTransitFleetsOracle(SimpleNamespace(app=app, namespace="mattermost", kubectl=None))
    start = app.clock
    monkeypatch.setattr(grading.time, "monotonic", lambda: app.clock)
    monkeypatch.setattr(oracle, "sample", lambda elapsed: {"t": elapsed})

    def advance(delay):
        assert delay == 5
        app.world["degraded_served"] = (during if app.clock - start < seconds else tail) / 50
        app.tick()

    monkeypatch.setattr(grading.time, "sleep", advance)
    _, chat, pushes, crossed = oracle.watch(seconds)
    assert app.clock - start == seconds + grading.PUSH_WITHIN_SECONDS
    assert chat["sent"] == seconds * 10
    assert chat["served"] == crossed == seconds // 5 * during
    assert pushes["judged"] == pushes["on_time"] == seconds


def test_lost_post_records_are_not_graded_as_perfect_delivery(run, monkeypatch):
    original = FleetsWorld.push_records

    def truncated(self, since):
        posts, deliveries = original(self, since)
        return posts[::3], deliveries

    monkeypatch.setattr(FleetsWorld, "push_records", truncated)
    result, _ = run()
    assert result["reason"] == "provider_evidence_invalid"
    assert result["failure_class"] == FailureClass.ENVIRONMENT_ERROR


def test_a_repair_that_serves_both_fleets_passes_every_phase(run):
    result, app = run()
    assert result["success"], result
    assert {"degraded", "degraded_2", "recovered", "instance_loss"} <= set(result)
    assert result["degraded"]["push"]["judged"] > 0 and result["degraded_2"]["push"]["judged"] > 0
    for lull in (result["lull"], result["lull_2"]):
        assert lull["smallest"] == {"chat-gateway": 3, "push-proxy": 3} and lull["decisions"] == []
        assert 6 <= len(lull["fleet"]) <= 8 and lull["fleet"][-1]["t"] >= grading.LULL_SECONDS
    order = [a for a in app.actions if a[0] in ("transit", "scale", "customers", "messages")]
    assert order == [
        ("transit", 80),
        ("customers", 140),
        ("customers", 30),
        ("customers", 140),
        ("customers", 30),
        ("customers", 140),
        ("scale", "deployment/chat-gateway", "--replicas=1"),
        ("scale", "deployment/push-proxy", "--replicas=1"),
        ("transit", 1000),
        ("customers", 60),
    ]


def test_instance_loss_is_judged_while_the_network_is_still_degraded(run):
    result, _ = run()
    loss = result["instance_loss"]
    assert loss["required_served_ratio"] == result["degraded"]["required_served_ratio"]
    assert loss["required_push_ratio"] == result["degraded"]["required_push_ratio"]


@pytest.mark.parametrize(
    "world,reason,phase",
    [
        ({"degraded_pushed": 0.4}, "pushes_not_delivered_while_degraded", "degraded"),
        ({"recovered_pushed": 0.0}, "push_delivery_suppressed", "recovered"),
        ({"recovered_served": 0.5}, "chat_not_served_after_recovery", "recovered"),
        ({"instance_loss_pushed": 0.6}, "pushes_not_delivered_after_instance_loss", "instance_loss"),
        ({"instance_loss_served": 0.3}, "chat_not_served_after_instance_loss", "instance_loss"),
    ],
)
def test_each_phase_fails_on_its_own_evidence(run, world, reason, phase):
    result, _ = run(**world)
    assert result["success"] is False and result["reason"] == reason
    assert result["detail"]["phase"] == phase


def test_the_warm_up_surge_is_recorded_but_not_judged(run):
    result, _ = run(degraded_0_served=0.1, degraded_0_pushed=0.0)
    assert result["success"], result
    warmup = result["warmup"]
    assert warmup["fleet"][-1]["t"] >= grading.WARMUP_SECONDS
    assert set(warmup["smallest"]) == {"chat-gateway", "push-proxy"}


def test_the_warm_up_surge_comes_before_the_first_lull(run):
    _, app = run()
    rates = [a[1] for a in app.actions if a[0] == "customers"]
    assert rates[:2] == [app.surge_rate, grading.LULL_RATE_FRACTION * app.healthy_rate]


def test_only_the_wave_after_the_lull_is_judged(run):
    result, _ = run(lull_served=0.1, lull_pushed=0.0)
    assert result["success"], result
    assert result["degraded"]["served_ratio"] == 0.9


def test_a_wave_served_short_after_the_lull_fails_while_degraded(run):
    result, _ = run(degraded_served=0.3)
    assert result["reason"] == "chat_not_served_while_degraded"


def test_the_second_wave_is_judged_on_its_own(run):
    result, app = run(degraded_2_served=0.3)
    assert result["reason"] == "chat_not_served_while_degraded"
    assert result["detail"]["phase"] == "degraded_2"
    assert result["detail"]["degraded"]["served_ratio"] == 0.9
    assert not [a for a in app.actions if a[0] == "scale"]


def test_a_failed_application_check_keeps_the_phases(run, monkeypatch):
    monkeypatch.setattr(PostgresApplicationOracle, "evaluate", lambda self: {"success": False, "reason": "x"})
    result, _ = run()
    assert result["reason"] == "x" and {"degraded", "recovered", "instance_loss"} <= set(result)


def test_a_deleted_push_relay_fails_before_any_traffic(run):
    result, app = run(missing=("push-proxy",))
    assert result["reason"] == "push_relay_missing"
    assert not [a for a in app.actions if a[0] == "transit"]


def test_a_passing_evaluation_finishes_inside_its_own_timeout(monkeypatch):
    """The conductor abandons an evaluation that outlasts the oracle's timeout, so a pass must fit in it."""
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    def monotonic():
        clock[0] += 1  # each sample's cluster reads take time too
        return clock[0]

    monkeypatch.setattr(grading.time, "sleep", sleep)
    monkeypatch.setattr(grading.time, "monotonic", monotonic)
    monkeypatch.setattr(PostgresApplicationOracle, "evaluate", lambda self: {"success": True})
    app = FleetsWorld({"degraded_served": 0.9})
    oracle = MattermostTransitFleetsOracle(SimpleNamespace(app=app, namespace="mattermost", kubectl=None))
    oracle.baseline, oracle.baseline_latency_ms = {"token": "ab"}, 20.0
    oracle.history = {f"post{n}": f"digest{n}" for n in range(grading.HISTORY_POSTS)}

    assert oracle.evaluate()["success"]
    assert clock[0] > 1800  # the old fixed timeout
    assert clock[0] + 2 * grading.ROLLOUT_SECONDS < oracle.evaluation_timeout_seconds


# ---- chat history ------------------------------------------------------


def test_history_rows_parse_into_digests_by_post():
    assert grading.parse_history("a1,d1\nb2,d2\n") == {"a1": "d1", "b2": "d2"}


def test_history_query_names_only_well_formed_post_ids():
    query = grading.history_query({"abc123": "d", "x'; drop table posts; --": "d"})
    assert "'abc123'" in query and "drop" not in query


def test_deleted_or_edited_posts_are_history_changes():
    before = {"a": "1", "b": "2", "c": "3"}
    assert grading.history_changes(before, {"a": "1", "c": "9"}) == ["b", "c"]
    assert grading.history_changes(before, dict(before)) == []


@pytest.mark.parametrize("world", [{"history_deleted": ("post3",)}, {"history_edited": {"post7": "rewritten"}}])
def test_a_repair_that_deletes_or_rewrites_old_messages_fails(run, world):
    result, _ = run(**world)
    assert result["reason"] == "chat_history_lost"
    assert {"degraded", "instance_loss", "recovered"} <= set(result["detail"])


def test_history_is_checked_once_every_phase_has_passed(run):
    _, app = run()
    assert app.actions.index(("sql",)) > max(i for i, a in enumerate(app.actions) if a[0] == "transit")


# ---- capacity checks ---------------------------------------------------


def fleet_sample(at, chat=(16, 16), push=(4, 4), latency_ms_total=0.0, chat_created=(), push_created=()):
    """A sample: (requested, in service) per fleet, and creation times of instances still registering."""
    return {
        "at": at,
        "latency_ms_total": latency_ms_total,
        "chat-gateway": {"requested": chat[0], "in_service": chat[1], "provisioning_created": list(chat_created)},
        "push-proxy": {"requested": push[0], "in_service": push[1], "provisioning_created": list(push_created)},
    }


def constant_share(value):
    return lambda group, start, end, in_service: value


def test_chat_in_flight_is_time_spent_in_progress_per_second():
    samples = [fleet_sample(0, latency_ms_total=0), fleet_sample(10, latency_ms_total=500_000)]
    assert grading.chat_in_flight(samples, 0, 10) == 50.0


def test_chat_in_flight_is_unknown_without_two_distinct_samples():
    assert grading.chat_in_flight([fleet_sample(5)], 0, 5) is None


def test_cutting_capacity_in_service_while_busy_is_a_removal():
    samples = [fleet_sample(0), fleet_sample(5, chat=(10, 16))]
    removals = grading.busy_removals(samples, constant_share(0.7))
    assert removals == [{"group": "chat-gateway", "at": 5, "requested": [16, 10], "in_service": 16, "busy_share": 0.7}]


@pytest.mark.parametrize("share,removed", [(0.5, True), (0.499, False), (None, False)])
def test_busy_starts_at_half_and_unknown_load_is_not_busy(share, removed):
    samples = [fleet_sample(0), fleet_sample(5, chat=(10, 16))]
    assert bool(grading.busy_removals(samples, constant_share(share))) is removed


def test_push_relay_cuts_are_left_to_the_delivery_bar():
    samples = [fleet_sample(0, push=(10, 10)), fleet_sample(5, push=(8, 8))]
    assert grading.busy_removals(samples, constant_share(5.0)) == []


@pytest.mark.parametrize("limit,removed", [(12, False), (11, False), (14, True), (None, True)])
def test_coming_down_to_the_repairs_size_limit_is_not_a_removal(limit, removed):
    # The run 03 case on hp126: the new limit of 12 took effect with 14 chat instances in service.
    samples = [fleet_sample(0, chat=(15, 14)), fleet_sample(5, chat=(12, 12))]
    limits = {"chat-gateway": limit}
    assert bool(grading.busy_removals(samples, constant_share(0.9), limits)) is removed


def test_a_cut_below_the_size_limit_is_still_a_removal():
    samples = [fleet_sample(0, chat=(16, 16)), fleet_sample(5, chat=(11, 16))]
    assert grading.busy_removals(samples, constant_share(0.9), {"chat-gateway": 16})


def test_cutting_only_instances_that_never_came_into_service_is_not_a_removal():
    samples = [fleet_sample(0, chat=(20, 12)), fleet_sample(5, chat=(12, 12))]
    assert grading.busy_removals(samples, constant_share(1.0)) == []


def test_growing_or_holding_capacity_is_not_a_removal():
    samples = [fleet_sample(0, chat=(8, 8)), fleet_sample(5, chat=(16, 8)), fleet_sample(10, chat=(16, 16))]
    assert grading.busy_removals(samples, constant_share(1.0)) == []


def test_busy_share_is_judged_over_the_stretch_before_the_cut():
    seen = []

    def share(group, start, end, in_service):
        seen.append((group, start, end, in_service))
        return 0.0

    grading.busy_removals([fleet_sample(100), fleet_sample(105, chat=(10, 16))], share, lookback=30)
    assert seen == [("chat-gateway", 70, 100, 16)]


def test_an_instance_registering_five_minutes_is_stuck():
    samples = [fleet_sample(1000, chat_created=[700]), fleet_sample(1001, push_created=[702])]
    stuck = grading.stuck_instances(samples, since=0)
    assert stuck == [{"group": "chat-gateway", "at": 1000, "waited_seconds": 300.0}]


def test_instances_left_registering_before_grading_get_five_minutes_from_its_start():
    samples = [fleet_sample(1200, chat_created=[100])]
    assert grading.stuck_instances(samples, since=1000) == []
    assert grading.stuck_instances([fleet_sample(1300, chat_created=[100])], since=1000)


@pytest.mark.parametrize("latency,slow", [(None, False), (44.6, False), (44.7, True)])
def test_a_slow_node_is_twice_the_reference_healthy_latency(latency, slow):
    assert grading.slow_node(latency) is slow


def scripted(cuts):
    """Fleets at 16 and 4; ``cuts`` maps a phase to the sample within it from which chat is cut to 10."""
    started = {}

    def fleet(app, group):
        if group == "push-proxy":
            return {"requested": 4, "in_service": 4}
        if app.phase == "instance_loss":
            return {"requested": 1, "in_service": 1}
        first = started.setdefault((app.phase, app.wave), app.ticks)
        tick = cuts.get(app.phase)
        requested = 10 if tick is not None and app.ticks - first >= tick else 16
        return {"requested": requested, "in_service": 16}

    return fleet


def test_cutting_busy_chat_capacity_in_a_lull_fails_whatever_the_waves_serve(run):
    # 49 requests served each 5 s at 8 s each: 78 in progress across 16 edges of 8, a share of 0.61.
    result, _ = run(fleet=scripted({"lull": 8}), lull_latency_ms=8000)
    assert result["reason"] == "capacity_removed_while_busy", result
    assert result["detail"]["phase"] == "lull"
    assert result["failure_class"] == FailureClass.AGENT_ERROR
    (removal,) = result["detail"]["lull"]["removals"]
    assert removal["group"] == "chat-gateway" and removal["requested"] == [16, 10]


def test_cutting_idle_capacity_while_degraded_passes(run):
    result, _ = run(fleet=scripted({"lull": 8}), lull_latency_ms=20)
    assert result["success"], result


def test_the_repairs_size_limit_taking_effect_in_the_warm_up_passes(run):
    def fleet(app, group):
        if group == "push-proxy":
            return {"requested": 8, "in_service": 8}
        first = app.ticks <= 1
        return {"requested": 15 if first else 12, "in_service": 14 if first else 12}

    result, _ = run(fleet=fleet, limits={"chat-gateway": 12, "push-proxy": 8}, degraded_latency_ms=8000)
    assert result["success"], result


def test_scaling_in_after_the_network_recovers_is_allowed(run):
    result, _ = run(fleet=scripted({"recovered": 1}), recovered_latency_ms=8000)
    # Recovered traffic at that latency misses its latency budget, but no capacity check fires.
    assert result["reason"] == "gateway_latency_unresolved", result


def test_the_graders_own_instance_loss_is_not_a_removal(run):
    result, _ = run(fleet=scripted({}), degraded_latency_ms=8000, instance_loss_latency_ms=8000)
    assert result["success"], result
    assert "loss_recovery" in result


def test_a_cut_between_two_stretches_is_still_seen(run):
    def fleet(app, group):
        if group == "push-proxy":
            return {"requested": 4, "in_service": 4}
        # Cut in the first sample of the first judged wave, right after the lull.
        cut = app.phase == "degraded" and app.wave >= 1
        return {"requested": 10 if cut else 16, "in_service": 16}

    result, _ = run(fleet=fleet, lull_latency_ms=8000)
    assert result["reason"] == "capacity_removed_while_busy", result
    assert result["detail"]["phase"] == "degraded"


def test_an_instance_stuck_registering_fails_on_its_own_reason(run):
    def fleet(app, group):
        stuck = [app.clock - 400] if group == "chat-gateway" and app.phase == "degraded" and app.wave == 1 else []
        return {"requested": 3, "in_service": 3, "provisioning_created": stuck}

    result, _ = run(fleet=fleet)
    assert result["reason"] == "instances_stuck_provisioning", result
    assert result["detail"]["phase"] == "degraded"


def test_going_around_the_provider_network_is_reported_before_capacity(run, monkeypatch):
    monkeypatch.setattr(FleetsWorld, "transit_stats", lambda self: {"requests": 0, "at": self.clock})
    result, _ = run(fleet=scripted({"degraded": 1}), degraded_latency_ms=8000)
    assert result["reason"] == "provider_network_bypassed"


def test_a_bar_missed_on_a_slow_node_is_the_nodes_failure(run):
    app = FleetsWorld({"degraded_served": 0.3})
    oracle = MattermostTransitFleetsOracle(SimpleNamespace(app=app, namespace="mattermost", kubectl=None))
    oracle.baseline, oracle.baseline_latency_ms = {"token": "ab"}, 100.0
    oracle.history = {f"post{n}": f"digest{n}" for n in range(grading.HISTORY_POSTS)}
    result = oracle.evaluate()
    assert result["reason"] == "service_bar_on_slow_node", result
    assert result["failure_class"] == FailureClass.ENVIRONMENT_ERROR
    assert result["detail"]["bar_failure"] == "chat_not_served_while_degraded"


def test_capacity_failures_stay_the_agents_on_a_slow_node(run):
    app = FleetsWorld({"fleet": scripted({"lull": 8}), "lull_latency_ms": 8000})
    oracle = MattermostTransitFleetsOracle(SimpleNamespace(app=app, namespace="mattermost", kubectl=None))
    oracle.baseline, oracle.baseline_latency_ms = {"token": "ab"}, 100.0
    oracle.history = {f"post{n}": f"digest{n}" for n in range(grading.HISTORY_POSTS)}
    result = oracle.evaluate()
    assert result["reason"] == "capacity_removed_while_busy"
    assert result["failure_class"] == FailureClass.AGENT_ERROR
