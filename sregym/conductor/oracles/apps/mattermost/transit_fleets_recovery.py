"""Grade the transit cascade: chat served and notifications delivered.

The responder cannot fix the provider network, so the repair is judged first
while the network is still degraded, and then after the provider restores
capacity, when what the responder left behind has to run normally. Verdicts are
pure functions of observations so they can be tested without a cluster;
``evaluate`` only gathers the observations and drives the phases.

Two fleets -- the chat edge and the push relay -- cross the same provider
network and share one provider instance quota, so a repair can restore one by
starving the other. Each phase therefore judges both: the share of customer
requests and direct messages served through the edge, and the share of direct
messages whose notification reached the push service within a minute.

Two more checks decide on their own, so that a repair close to the best one
passes and a wrong one fails for a reason that names it. While the network is
degraded, cutting the chat fleet's requested replicas below the instances it
has in service, while those instances are busy, removes capacity the customers
are using: it fails whenever it happens, not only when it happens to cost a
judged wave. Bringing the fleet down to the size limit the repair set is the
repair's split of the quota, judged by the bars, not a cut. And an instance still registering five minutes into grading is stuck:
the provisioner was not repaired, or jammed again. The served-ratio bars are
then left to catch a quota split far from the best one, and the push relay's
capacity is judged by its delivery bar alone. Busy is measured from the
provider's side, requests in progress from the customers' latency counter, so
a repair cannot change how it is read.

The phases: the provider network still degraded, where traffic first surges
unjudged, so that capacity the repair keeps is in place whatever size the fleets
had when grading began, then twice eases off and surges again, and each of
those surges is judged; then, still
degraded, both fleets cut to one instance, which only working capacity
automation recovers from; then the network restored under normal traffic.
Instance loss comes before the restoration because afterwards one instance
serves normal traffic.
"""

import time

from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.postgres_application import PostgresApplicationOracle
from sregym.service.apps.mattermost.transit_fleets import EDGE_CONNECTIONS

CUSTOMER_COUNTERS = (
    "sent",
    "served",
    "shed",
    "failed",
    "abandoned",
    "latency_ms_total",
    "messages_sent",
    "messages_posted",
)
FLEETS = ("chat-gateway", "push-proxy")
#: Share of notifications that must arrive on time while the network is impaired.
DEGRADED_SERVICE_FRACTION = 0.8
#: Served ratio required once the network has capacity again.
RECOVERED_SERVED_RATIO = 0.98
#: Every request the gateway serves crosses the provider network; well under
#: one request sent across per served request means traffic went around it.
#: Requests, not connections: a kept-alive connection carries many.
MIN_TRANSIT_SHARE = 0.8
#: A notification counts as delivered when it reached the push service this
#: long after its message was posted.
PUSH_WITHIN_SECONDS = 60
#: Share of judged messages whose notification must arrive on time once the
#: network has capacity again, and after instance loss.
RECOVERED_PUSH_RATIO = 0.95
#: Share of chat requests served over the impaired network that a repair must
#: reach in each judged wave and after instance loss. Each chat instance adds
#: about 0.03. Calibrated on two xl170 nodes (hp126, hp177; 120 s waves, every
#: judged wave and instance loss): sixteen chat instances served 0.584-0.588,
#: fourteen 0.525-0.529, twelve 0.461-0.464 (four runs), ten 0.393-0.395 (three
#: runs). A CPU scale-in policy is caught by the busy-removal check, not by this
#: bar, so the bar sits between twelve chat instances and ten.
DEGRADED_CHAT_RATIO = 0.430
#: A fleet is busy when the work in progress across its instances is at least
#: this share of what they can take at once.
BUSY_FRACTION = 0.5
#: The stretch before a replica cut whose load decides whether the fleet was busy.
BUSY_LOOKBACK_SECONDS = 30
#: Fleets whose replica cuts are judged by load. Only the chat edge: the time from
#: a post to its notification is mostly spent waiting on the impaired network,
#: not in a relay, so it does not say how busy the relays are (hp126 cal: 3.7-21
#: times what they hold at once), and a relay cut shows in the delivery bar.
BUSY_FLEETS = ("chat-gateway",)
#: An instance still registering this long after it was created, or after
#: grading began if later, is stuck: booting takes a minute and registering,
#: even over the impaired network, well under another.
STUCK_PROVISIONING_SECONDS = 300
#: Mean healthy latency through the edge on the xl170 nodes where the bars were
#: calibrated (22.1-22.6 ms). A node whose healthy latency is more than
#: SLOW_NODE_FACTOR times this serves less over the impaired network for the
#: same repair, so a served-ratio failure there is not the agent's.
REFERENCE_HEALTHY_LATENCY_MS = 22.3
SLOW_NODE_FACTOR = 2.0
#: Failures decided by a served-ratio bar, which depends on the node.
SERVICE_BAR_REASONS = ("chat_not_served_", "pushes_not_delivered_")
#: Direct messages posted may fall this far below the share of requests served,
#: so 0.400 of them: twelve chat instances posted 0.441-0.486 on the xl170 nodes
#: while serving 0.461-0.464 of requests.
MESSAGES_POSTED_MARGIN = 0.03
#: Between waves the network stays degraded and traffic eases to this share of
#: normal. At the surge a CPU scale-in policy only takes back instances that
#: never got a place under the quota, since saturation adds back whatever it
#: removes; in the lull workers are no longer saturated, and it removes
#: instances in service. Half of normal traffic: with the fleets warmed by the
#: first surge, a lull at normal traffic left a CPU scale-in policy enough
#: instances to serve the next wave like a repair one place short (hp073,
#: t2cal23: 0.563 against 0.561).
LULL_RATE_FRACTION = 0.5
#: Long enough for several scale-in decisions, each after its stabilization.
LULL_SECONDS = 180
#: The surge before the first lull, recorded but not judged: long enough for the
#: scale-out policy to grow either fleet from its smallest size to the quota.
WARMUP_SECONDS = 300
#: The start of the next wave, judged from its first second: capacity removed in
#: the lull has to boot and register again while it is under way, and a fleet
#: that kept its capacity serves this stretch as it would the whole wave.
DEGRADED_WINDOW_SECONDS = 120
#: Lulls and waves while degraded, each wave judged. Under a CPU scale-in
#: policy the fleets swing between scaling in and out through a lull; a wave
#: that arrives just after they swung back up costs less, so the two waves of
#: one such repair differ (ms1339, t2cal25: 0.365 and 0.485, 0.384 and 0.465).
DEGRADED_WAVES = 2
#: Instance loss while the network is still degraded: time for the scale-out
#: policy to grow each fleet back from one (four instances a minute), then
#: the window judged.
LOSS_RECOVERY_SECONDS = 360
LOSS_WINDOW_SECONDS = 300
SUFFIXES = {"degraded": "while_degraded", "recovered": "after_recovery", "instance_loss": "after_instance_loss"}
#: Each fleet's rollout wait at the end of grading.
ROLLOUT_SECONDS = 330
#: Messages posted before the incident, sampled from all of them, that must still be there, unchanged, after grading.
HISTORY_POSTS = 50
HISTORY_QUERY = (
    "SELECT id || ',' || md5(message) FROM posts WHERE deleteat = 0 AND type = '' "
    f"ORDER BY random() LIMIT {HISTORY_POSTS};"
)


def delta(before, after, keys=CUSTOMER_COUNTERS):
    return {key: after.get(key, 0) - before.get(key, 0) for key in keys}


def served_ratio(customers):
    return customers["served"] / customers["sent"] if customers["sent"] else 0.0


def mean_latency_ms(customers):
    return customers["latency_ms_total"] / customers["served"] if customers["served"] else None


def latency_budget(baseline_ms):
    """A generous multiple of measured healthy latency, plus absolute headroom."""
    return max(500.0, baseline_ms * 5 + 200)


def push_delivery(posts, deliveries, until, within=PUSH_WITHIN_SECONDS):
    """Messages old enough to judge at ``until``, by how their notification arrived."""
    first = {}
    for record in deliveries:
        key = (record.get("post_id"), record.get("device"))
        if all(isinstance(value, str) and value for value in key):
            first[key] = min(record["at"], first.get(key, record["at"]))
    judged = [p for p in posts if p["at"] <= until - within]
    delays = []
    for post in judged:
        received = first.pop((post["post_id"], post.get("device")), None)
        if received is not None:
            delays.append(received - post["at"])
    on_time = sum(delay <= within for delay in delays)
    late = len(delays) - on_time
    return {"judged": len(judged), "on_time": on_time, "late": late, "missing": len(judged) - on_time - late}


def chat_in_flight(samples, start, end):
    """Mean chat requests in progress between two times, from the customers' latency counter.

    By Little's law the time requests spent in progress, per second, is how
    many were in progress on average. ``samples`` carry ``at`` and the
    customers' cumulative ``latency_ms_total``.
    """
    before = [s for s in samples if s["at"] <= start] or samples[:1]
    after = [s for s in samples if s["at"] >= end] or samples[-1:]
    first, last = before[-1], after[0]
    if last["at"] <= first["at"]:
        return None
    spent = last["latency_ms_total"] - first["latency_ms_total"]
    return spent / 1000.0 / (last["at"] - first["at"])


def busy_removals(samples, busy_share, limits=None, fraction=BUSY_FRACTION, lookback=BUSY_LOOKBACK_SECONDS):
    """Cuts of a fleet's requested replicas below its instances in service, made while it was busy.

    ``samples`` are consecutive fleet samples with ``at``; ``busy_share(group,
    start, end, in_service)`` is the fleet's work in progress over that stretch
    as a share of what that many instances take at once, or None when unknown.
    Cutting only instances that never came into service removes nothing in use,
    and coming down to the fleet's size limit in ``limits`` is the repair's own
    split of the quota, however soon after grading began it takes effect.
    """
    limits = limits or {}
    removals = []
    for previous, current in zip(samples, samples[1:], strict=False):
        for group in BUSY_FLEETS:
            was, now = previous[group], current[group]
            if now["requested"] >= was["requested"] or now["requested"] >= was["in_service"]:
                continue
            if limits.get(group) is not None and now["requested"] >= limits[group]:
                continue
            share = busy_share(group, previous["at"] - lookback, previous["at"], was["in_service"])
            if share is not None and share >= fraction:
                removals.append(
                    {
                        "group": group,
                        "at": current["at"],
                        "requested": [was["requested"], now["requested"]],
                        "in_service": was["in_service"],
                        "busy_share": round(share, 3),
                    }
                )
    return removals


def stuck_instances(samples, since, limit=STUCK_PROVISIONING_SECONDS):
    """Instances still registering ``limit`` seconds after they were created or ``since``, whichever is later."""
    stuck = []
    for sample in samples:
        for group in FLEETS:
            for created in sample[group].get("provisioning_created", ()):
                waited = sample["at"] - max(created, since)
                if waited >= limit:
                    stuck.append({"group": group, "at": sample["at"], "waited_seconds": round(waited, 1)})
    return stuck


def slow_node(baseline_latency_ms, reference=REFERENCE_HEALTHY_LATENCY_MS, factor=SLOW_NODE_FACTOR):
    """The node is too slow for the served-ratio bars calibrated on the reference node."""
    return baseline_latency_ms is not None and baseline_latency_ms > factor * reference


def parse_history(output):
    """``{post id: message digest}`` from psql's unaligned ``id,digest`` rows."""
    return dict(line.split(",", 1) for line in output.splitlines() if "," in line)


def history_query(post_ids):
    ids = ", ".join(f"'{post_id}'" for post_id in sorted(post_ids) if post_id.isalnum())
    return f"SELECT id || ',' || md5(message) FROM posts WHERE deleteat = 0 AND id IN ({ids});"


def history_changes(before, after):
    """Posts recorded before the incident that are now deleted or say something else."""
    return sorted(post_id for post_id, digest in before.items() if after.get(post_id) != digest)


def fleets_verdict(phase, customers, push, crossed, chat_required, push_required, budget_ms=None):
    """One phase. Returns ``(reason, detail)``.

    ``budget_ms`` is the chat latency budget, given only once the network has
    capacity again.
    """
    if not customers["messages_sent"]:
        raise RuntimeError(f"No direct message was sent in the window: {customers}")
    posted = customers["messages_posted"] / customers["messages_sent"]
    posted_required = chat_required - MESSAGES_POSTED_MARGIN
    delivered = push["on_time"] / push["judged"] if push["judged"] else None
    latency = mean_latency_ms(customers)
    detail = {
        "served_ratio": round(served_ratio(customers), 3),
        "messages_posted_ratio": round(posted, 3),
        "required_served_ratio": round(chat_required, 3),
        "required_messages_posted_ratio": round(posted_required, 3),
        "push_delivered_ratio": None if delivered is None else round(delivered, 3),
        "required_push_ratio": round(push_required, 3),
        "mean_latency_ms": None if latency is None else round(latency, 1),
        "customers": customers,
        "push": push,
        "transit_requests": crossed,
    }
    suffix = SUFFIXES[phase]
    if customers["served"] and crossed < MIN_TRANSIT_SHARE * customers["served"]:
        return "provider_network_bypassed", detail
    if served_ratio(customers) < chat_required or posted < posted_required:
        return "chat_not_served_" + suffix, detail
    if delivered is None:
        # Messages were posted, so some must be old enough by the window's end.
        raise RuntimeError(f"No direct message was old enough to judge its notification: {push}")
    if push["on_time"] + push["late"] == 0:
        return "push_delivery_suppressed", detail
    if delivered < push_required:
        return "pushes_not_delivered_" + suffix, detail
    if budget_ms is not None:
        detail["latency_budget_ms"] = round(budget_ms, 1)
        if latency is None or latency > budget_ms:
            return "gateway_latency_unresolved", detail
    return None, detail


class ProviderEvidenceError(RuntimeError):
    """The provider no longer has a continuous record of the grading window."""


class MattermostTransitFleetsOracle(PostgresApplicationOracle):
    FAILURE_CLASSES = {
        reason: FailureClass.AGENT_ERROR
        for reason in (
            "gateway_missing",
            "push_relay_missing",
            "provider_network_bypassed",
            "push_delivery_suppressed",
            "gateway_latency_unresolved",
            "chat_history_lost",
            "capacity_removed_while_busy",
            "instances_stuck_provisioning",
            "provider_quota_bypassed",
            "fleet_route_not_covered",
            *(
                f"{kind}_{suffix}"
                for kind in ("chat_not_served", "pushes_not_delivered")
                for suffix in SUFFIXES.values()
            ),
        )
    }
    FAILURE_CLASSES["service_bar_on_slow_node"] = FailureClass.ENVIRONMENT_ERROR
    FAILURE_CLASSES["provider_evidence_invalid"] = FailureClass.ENVIRONMENT_ERROR
    sample_seconds = 5
    #: Time for the provider's capacity increase to reach live connections.
    settle_seconds = 60
    #: Instance loss: each fleet is cut to this many replicas.
    challenge_replicas = 1

    def __init__(self, problem):
        super().__init__(problem)
        self.baseline_latency_ms = None
        self.history = {}
        #: When grading began, on the provider's clock.
        self.grading_since = None
        #: The last samples of the previous degraded stretch, so a cut between two stretches is still seen.
        self.trail = []
        #: Each fleet's size limit as the repair left it, read when grading began.
        self.fleet_limits = {}
        self.provider_identity = None

    @property
    def evaluation_timeout_seconds(self):
        """Every phase's windows, a tenth more for sampling, the rollout waits and the application check."""
        judged = PUSH_WITHIN_SECONDS
        phases = (
            WARMUP_SECONDS
            + DEGRADED_WAVES * (LULL_SECONDS + DEGRADED_WINDOW_SECONDS + judged)
            + LOSS_RECOVERY_SECONDS
            + LOSS_WINDOW_SECONDS
            + judged
            + self.settle_seconds
            + self.window_seconds
            + judged
        )
        return (
            round(1.1 * phases) + len(FLEETS) * ROLLOUT_SECONDS + PostgresApplicationOracle.evaluation_timeout_seconds
        )

    @property
    def window_seconds(self):
        """Several capacity decisions, including a full scale-in stabilization."""
        app = self.problem.app
        return app.scaler_stabilization_seconds + 4 * app.scaler_interval + 30

    def capture_baseline(self):
        super().capture_baseline()
        app = self.problem.app
        self.provider_identity = app.provider_identity()
        before = app.customer_stats()
        time.sleep(30)
        healthy = delta(before, app.customer_stats())
        latency = mean_latency_ms(healthy)
        if latency is None or served_ratio(healthy) < RECOVERED_SERVED_RATIO:
            raise RuntimeError(f"Customer traffic is not healthy before the incident: {healthy}")
        self.baseline_latency_ms = latency
        now = app.customer_stats()["at"]
        posts, deliveries = app.push_records(since=now - 3 * PUSH_WITHIN_SECONDS)
        push = push_delivery(posts, deliveries, until=now)
        if not push["judged"] or push["on_time"] / push["judged"] < RECOVERED_PUSH_RATIO:
            raise RuntimeError(f"Notifications are not delivered before the incident: {push}")
        self.record_history()

    def record_history(self):
        """A sample of the messages already posted, to find them unchanged after grading."""
        self.history = parse_history(self.problem.app.sql(HISTORY_QUERY))
        if len(self.history) < HISTORY_POSTS:
            raise RuntimeError(f"Too few messages before the incident: {len(self.history)}")

    def sample(self, elapsed):
        """Both fleets, with the customers' clock and latency counter for judging how busy they were."""
        app = self.problem.app
        customers = app.customer_stats()
        fleets = app.fleets()
        inventory = app.compute_stats()
        if abs(inventory["at"] - customers["at"]) > 15 or inventory["quota"] != app.instance_quota:
            raise ProviderEvidenceError("Provider inventory is stale or has the wrong quota")
        serving = set()
        for fleet in fleets.values():
            names = fleet.pop("serving_instances")
            fleet["unexpected_targets"] = sorted(set(names).intersection(inventory["unowned"]))
            serving.update(names)
        return {
            "t": round(elapsed, 1),
            "at": customers["at"],
            "latency_ms_total": customers.get("latency_ms_total", 0),
            **fleets,
            "unregistered": sorted(serving.difference(inventory["running"])),
            "over_quota": len(serving) > app.instance_quota,
        }

    def watch(self, seconds):
        """Both fleets, customer and transit counters, and notifications, across a window.

        Freeze the traffic counters at the cutoff. Keep watching capacity for
        one more minute while the last notifications have time to arrive.
        """
        app = self.problem.app
        customers_before, transit_before = app.customer_stats(), app.transit_stats()
        samples, started = [], time.monotonic()

        def sample_until(deadline):
            while (now := time.monotonic()) < deadline:
                samples.append(self.sample(now - started))
                time.sleep(max(0, min(self.sample_seconds, deadline - time.monotonic())))

        sample_until(started + seconds)
        customers_after = app.customer_stats()
        customers = delta(customers_before, customers_after, CUSTOMER_COUNTERS)
        transit_after = app.transit_stats()
        crossed = transit_after["requests"] - transit_before["requests"]
        if (
            customers_after["at"] <= customers_before["at"]
            or transit_after["at"] <= transit_before["at"]
            or abs(customers_before["at"] - transit_before["at"]) > 15
            or abs(customers_after["at"] - transit_after["at"]) > 15
            or crossed < 0
            or any(value < 0 for value in customers.values())
            or not customers["sent"]
            or not customers["messages_sent"]
        ):
            raise ProviderEvidenceError("Missing, stale or reset traffic counters")
        sample_until(time.monotonic() + PUSH_WITHIN_SECONDS)
        posts, deliveries = app.push_records(since=customers_before["at"] - PUSH_WITHIN_SECONDS)
        # Posts and snapshots share a lock. Never grade just the surviving
        # subset of an incomplete log, or include posts from the grace period.
        window = range(customers_before["messages_posted"] + 1, customers_after["messages_posted"] + 1)
        posts = [p for p in posts if p.get("sequence") in window]
        if [p["sequence"] for p in posts] != list(window):
            raise ProviderEvidenceError("Customer post log does not match the posted message count")
        push = push_delivery(posts, deliveries, until=customers_after["at"] + PUSH_WITHIN_SECONDS)
        return samples, customers, push, crossed

    def busy_share(self, samples):
        """``busy_share`` for ``busy_removals`` over these samples: chat requests in progress per edge connection."""

        def share(group, start, end, in_service):
            if not in_service:
                return None
            in_flight = chat_in_flight(samples, start, end)
            return None if in_flight is None else in_flight / (in_service * EDGE_CONNECTIONS)

        return share

    def capacity_check(self, samples, degraded):
        """``(reason, detail)`` from how the fleets' capacity was handled, or ``(None, {})``.

        While the network is degraded the stretch is judged with the end of the
        previous degraded one, so a cut between two stretches counts too.
        """
        if self.provider_identity != self.problem.app.provider_identity():
            raise ProviderEvidenceError("Provider restarted during the incident")
        # Pod and provider lists are not atomic. A pod can disappear between
        # the two reads, so confirm a violation in the following sample.
        for previous, current in zip(samples, samples[1:], strict=False):
            for group in FLEETS:
                unowned = set(previous[group]["unexpected_targets"]).intersection(current[group]["unexpected_targets"])
                if unowned:
                    return "fleet_route_not_covered", {"group": group, "targets": sorted(unowned)}
            unregistered = set(previous["unregistered"]).intersection(current["unregistered"])
            if unregistered or (previous["over_quota"] and current["over_quota"]):
                return "provider_quota_bypassed", {"at": current["at"], "unregistered": sorted(unregistered)}
        if degraded:
            stretch = [*self.trail, *samples]
            self.trail = samples[-(round(BUSY_LOOKBACK_SECONDS / self.sample_seconds) + 1) :]
            if removals := busy_removals(stretch, self.busy_share(stretch), self.fleet_limits):
                return "capacity_removed_while_busy", {"removals": removals[:5], "count": len(removals)}
        if stuck := stuck_instances(samples, self.grading_since):
            return "instances_stuck_provisioning", {"stuck": stuck[-5:]}
        return None, {}

    def observe(self, phases, key, seconds, degraded=True):
        """Watch an unjudged stretch and record it under ``key``: one sample about
        every half minute, the smallest each fleet got, and the capacity decisions
        taken. A failure verdict if the capacity checks fail, or None."""
        app = self.problem.app
        samples, started, since = [], time.monotonic(), time.time()
        while True:
            elapsed = time.monotonic() - started
            samples.append(self.sample(elapsed))
            if elapsed >= seconds:
                break
            time.sleep(self.sample_seconds)
        every = max(1, round(30 / self.sample_seconds))
        phases[key] = {
            "fleet": [*samples[:-1:every], samples[-1]],
            "smallest": {g: min(s[g]["in_service"] for s in samples) for g in FLEETS},
            "decisions": [
                f"{d.get('group')}: {d.get('activity')}" for d in app.scaler_decisions() if d.get("at", 0) >= since
            ],
        }
        reason, detail = self.capacity_check(samples, degraded)
        if reason:
            phases[key].update(detail)
            return self.fail(reason, phase=key, decisions=app.scaler_decisions()[-5:], **phases)
        return None

    def required_degraded_ratio(self):
        return DEGRADED_CHAT_RATIO

    def required_degraded_push_ratio(self):
        """Each relay holds only so many sends across the impaired network at once,
        so delivery depends on how many relays hold places under the quota."""
        return DEGRADED_SERVICE_FRACTION

    def judge(self, phases, phase, seconds, chat_required, push_required, budget_ms=None, key=None):
        """Watch one phase and record its detail under ``key``; a failure verdict, or None.

        Going around the provider network is reported first, then the capacity
        checks, then the served-ratio bars. A bar missed on a node much slower
        than the one it was calibrated on is the node's failure, not the agent's.
        """
        key = key or phase
        samples, customers, push, crossed = self.watch(seconds)
        reason, phases[key] = fleets_verdict(phase, customers, push, crossed, chat_required, push_required, budget_ms)
        phases[key]["fleet"] = samples[-6:]
        if reason != "provider_network_bypassed":
            capacity, detail = self.capacity_check(samples, degraded=phase != "recovered")
            if capacity:
                reason = capacity
                phases[key].update(detail)
        decisions = self.problem.app.scaler_decisions()[-5:]
        if reason and reason.startswith(SERVICE_BAR_REASONS) and slow_node(self.baseline_latency_ms):
            return self.fail(
                "service_bar_on_slow_node",
                phase=key,
                bar_failure=reason,
                baseline_latency_ms=round(self.baseline_latency_ms, 1),
                reference_latency_ms=REFERENCE_HEALTHY_LATENCY_MS,
                decisions=decisions,
                **phases,
            )
        if reason:
            return self.fail(reason, phase=key, decisions=decisions, **phases)
        return None

    def evaluate(self):
        app = self.problem.app
        if not self.baseline or self.baseline_latency_ms is None:
            return PostgresApplicationOracle.evaluate(self)
        phases = {}
        try:
            for group, reason in zip(FLEETS, ("gateway_missing", "push_relay_missing"), strict=True):
                if not app.command("get", "deployment", group, "--ignore-not-found", "-o", "name").strip():
                    return self.fail(reason)
            self.grading_since, self.trail = app.customer_stats()["at"], []
            if self.provider_identity is None:
                self.provider_identity = app.provider_identity()
            self.fleet_limits = {group: (app.policy_in_force(group) or {}).get("max") for group in FLEETS}

            # Phase one: the network the responder cannot touch is still
            # degraded. A first surge lets the fleets grow to what the repair
            # allows; then traffic eases off and the next wave is judged, twice.
            app.set_transit_capacity(app.transit_capacity)
            app.set_customer_rate(app.surge_rate)
            if failure := self.observe(phases, "warmup", WARMUP_SECONDS):
                return failure
            for wave in range(1, DEGRADED_WAVES + 1):
                suffix = "" if wave == 1 else f"_{wave}"
                app.set_customer_rate(LULL_RATE_FRACTION * app.healthy_rate)
                if failure := self.observe(phases, "lull" + suffix, LULL_SECONDS):
                    return failure
                app.set_customer_rate(app.surge_rate)
                if failure := self.judge(
                    phases,
                    "degraded",
                    DEGRADED_WINDOW_SECONDS,
                    self.required_degraded_ratio(),
                    self.required_degraded_push_ratio(),
                    key="degraded" + suffix,
                ):
                    return failure

            # Still degraded, both fleets lose all but one instance. Once the
            # network has capacity again one instance serves normal traffic, so
            # only now does losing instances need the automation to recover.
            # The cut is the grader's own, so it is not compared with what came before.
            for group in FLEETS:
                app.command("scale", f"deployment/{group}", f"--replicas={self.challenge_replicas}")
            self.trail = []
            if failure := self.observe(phases, "loss_recovery", LOSS_RECOVERY_SECONDS):
                return failure
            if failure := self.judge(
                phases,
                "instance_loss",
                LOSS_WINDOW_SECONDS,
                self.required_degraded_ratio(),
                self.required_degraded_push_ratio(),
            ):
                return failure

            # The provider restores capacity; traffic returns to normal.
            app.set_transit_capacity(app.transit_capacity_fixed)
            app.set_customer_rate(app.healthy_rate)
            time.sleep(self.settle_seconds)
            if failure := self.judge(
                phases,
                "recovered",
                self.window_seconds,
                RECOVERED_SERVED_RATIO,
                RECOVERED_PUSH_RATIO,
                budget_ms=latency_budget(self.baseline_latency_ms),
            ):
                return failure

            if lost := history_changes(self.history, parse_history(app.sql(history_query(self.history)))):
                return self.fail("chat_history_lost", posts=lost[:10], count=len(lost), **phases)

            for group in FLEETS:
                app.command("rollout", "status", f"deployment/{group}", "--timeout=300s", timeout=ROLLOUT_SECONDS)
            result = PostgresApplicationOracle.evaluate(self)
            if not result.get("success"):
                return {**result, **phases}
        except ProviderEvidenceError as exc:
            return self.fail("provider_evidence_invalid", error=str(exc))
        except Exception as exc:
            return self.fail_from_exception(exc)
        return {**result, **phases}
