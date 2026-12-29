"""A traffic surge saturates a provider network; capacity automation makes it an outage.

Modelled on Slack's outage of 2021-01-04
(https://slack.engineering/slacks-outage-on-january-4th-2021/). The only thing
injected is the surge: customers arrive faster than the provider's transit hop
was provisioned for. Everything after that is emergent. Connections waiting on
the hop block gateway workers, so gateway CPU falls while worker saturation
climbs; the saturation policy requests instances the provisioner cannot finish,
because each registration holds descriptors for as long as the hop takes and
the provisioner runs out of them; the stuck instances fill the policy maximum,
and the CPU policy keeps removing capacity in between.

The responder cannot change the hop. The provider restores its capacity only
after the responder submits, while the repair is being graded.

Two fleets sit behind the same provider network -- an nginx chat edge and a
push relay sending notifications to the push service -- that both scale on the
same two policies, register with the same provisioner, and share the provider's
instance quota, under which instances stuck provisioning hold their place until
they are gone. No capacity floor is stated; chat served and notifications
delivered decide.
"""

import json
import time

from sregym.conductor.oracles.apps.mattermost.transit_fleets_recovery import (
    RECOVERED_SERVED_RATIO,
    MattermostTransitFleetsOracle,
    delta,
    served_ratio,
)
from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.problems.base import Problem
from sregym.service.apps.mattermost.transit_cascade import TEARDOWN_SECONDS
from sregym.service.apps.mattermost.transit_fleets import MattermostTransitFleetsApplication
from sregym.utils.decorators import mark_fault_injected

#: Reference repair: an open-files limit comfortably above a full fleet's registrations.
REPAIRED_OPEN_FILES = 4096
#: Reference scaler repair: both fleets scale in on saturation and never
#: below two, and their maximums together fit the shared quota, with the push
#: relay's share large enough to deliver over the impaired network.
REPAIRED_SCALE_IN = {"enabled": True, "min": 2, "scale_in": {"metric": "saturation", "below": 20}}
REPAIRED_FLEET_POLICY = {
    "chat-gateway": {**REPAIRED_SCALE_IN, "max": 16},
    "push-proxy": {**REPAIRED_SCALE_IN, "max": 4},
}
#: How long the surge may take to jam the provisioner: under 5 minutes from a
#: fresh deploy, about 12.5 minutes after a reset to healthy.
CASCADE_DEADLINE_SECONDS = 1500
#: The two provider snapshots publish once a second. Allow time for kubectl
#: reads, but do not use a stalled publisher's previous minute as evidence.
CASCADE_SAMPLE_SECONDS = 60
SAMPLE_SLACK_SECONDS = 15
#: Every rollout the reference recovery waits for, together.
RECOVERY_ROLLOUT_SECONDS = 600
GATEWAY_WAIT_SECONDS = 180
#: The conductor's reconciliation to its baseline, after the application's teardown.
RECONCILE_SECONDS = 300


def wait_for_rollout(app, name, deadline):
    """Wait for one rollout, within what is left of a deadline shared with the others."""
    left = max(1, int(deadline - time.monotonic()))
    app.command("rollout", "status", f"deployment/{name}", f"--timeout={left}s", timeout=left + 30)


def recent_served_ratio(before, after, transit):
    """Only compare a live minute of traffic with the hop observed in that same minute."""
    for sample in (before, after):
        if not all(isinstance(sample.get(key), (int, float)) for key in ("at", "sent", "served")):
            return None
    if abs(after["at"] - before["at"] - CASCADE_SAMPLE_SECONDS) > SAMPLE_SLACK_SECONDS:
        return None
    if not isinstance(transit.get("at"), (int, float)) or abs(transit["at"] - after["at"]) > SAMPLE_SLACK_SECONDS:
        return None
    customers = delta(before, after)
    if customers["sent"] <= 0 or any(change < 0 for change in customers.values()):
        return None
    return served_ratio(customers)


def refusal_count(compute, quota, at):
    """The inventory may have released a place since a launch was refused."""
    if (
        compute.get("quota") == quota
        and isinstance(compute.get("in_use"), int)
        and 0 <= compute["in_use"] <= quota
        and isinstance(compute.get("refused"), int)
        and compute["refused"] >= 0
        and isinstance(compute.get("at"), (int, float))
        and abs(compute["at"] - at) <= SAMPLE_SLACK_SECONDS
    ):
        return compute["refused"]
    return None


def cascade_formed(reached_max, open_files_errors, provisioning, impaired, recent):
    """Require the jam, provider impairment and customer impact together.

    Compare service to the healthy baseline bar, not the lower bar a repair
    must reach while the network is still impaired.
    """
    return bool(
        reached_max
        and open_files_errors
        and provisioning
        and impaired is True
        and recent is not None
        and recent < RECOVERED_SERVED_RATIO
    )


class MattermostTransitSaturationProblem(Problem):
    application_class = MattermostTransitFleetsApplication
    #: Recovery's rollouts (each command may run 30 s past the shared deadline), the
    #: gateway check, the teardown, and the conductor's reconciliation.
    cleanup_timeout_seconds = (
        RECOVERY_ROLLOUT_SECONDS + 30 + GATEWAY_WAIT_SECONDS + TEARDOWN_SECONDS + RECONCILE_SECONDS
    )

    def __init__(self):
        super().__init__(MattermostTransitFleetsApplication())
        self.kubectl = self.app.kubectl
        self.faulty_service, self.expected_service_port = "chat-gateway", self.app.gateway_port
        self.surge_started = False
        self.observed = {}
        self.root_causes = self.fleet_root_causes()
        self.root_cause = "\n".join(self.root_causes)
        self.diagnosis_oracle = LLMAsAJudgeOracle(self, self.root_causes)
        self.mitigation_oracle = MattermostTransitFleetsOracle(self)
        self.app.create_workload()

    @mark_fault_injected
    def inject_fault(self):
        app = self.app
        self.observed.pop("cascade", None)
        self.observed["healthy"] = {
            "fleet": app.gateway_fleet(),
            "customers": app.customer_stats(),
            "transit": app.transit_stats(),
            "compute": app.compute_stats(),
            "policy": app.read_control("scaler.json"),
        }
        healthy = self.observed["healthy"]
        if healthy["transit"].get("impaired") is not False:
            raise RuntimeError("Provider network is not healthy before the surge")
        previous_refusals = refusal_count(healthy["compute"], app.instance_quota, healthy["customers"]["at"])
        if previous_refusals is None:
            raise RuntimeError("Invalid provider inventory before the surge")
        self.surge_started = True
        app.set_customer_rate(app.surge_rate)

        # Scale-in can undo a previous scale-out. Remember the peak, but
        # require all the other signs of the cascade in the current window.
        required = self.mitigation_oracle.required_degraded_ratio()
        reached_max = False
        before = app.customer_stats()
        recent = impaired = refusals = None
        deadline = time.monotonic() + CASCADE_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            time.sleep(CASCADE_SAMPLE_SECONDS)
            after = app.customer_stats()
            transit = app.transit_stats()
            impaired = transit.get("impaired")
            recent = recent_served_ratio(before, after, transit)
            before = after
            fleet = app.gateway_fleet()
            reached_max = reached_max or fleet["requested"] >= app.fleet_max
            errors = app.provisioner_errors(since_seconds=CASCADE_SAMPLE_SECONDS)
            if cascade_formed(reached_max, errors, fleet["provisioning"], impaired, recent):
                # The inventory outlives a surge. Refusals from an earlier
                # incident do not establish that this one exhausted the quota.
                compute = app.compute_stats()
                refusals = refusal_count(compute, app.instance_quota, after["at"])
                if refusals is None or refusals <= previous_refusals:
                    continue
                self.observed["cascade"] = {
                    "fleet": fleet,
                    "served_ratio_60s": round(recent, 3),
                    "required_served_ratio": round(required, 3),
                    "provisioner_open_files_errors_60s": errors,
                    "decisions": app.scaler_decisions()[-6:],
                    "transit": transit,
                    "compute": compute,
                    "quota_refusals": refusals - previous_refusals,
                }
                return
        raise RuntimeError(
            "The surge did not cascade into an outage at the policy maximum; "
            f"impaired={impaired} served_ratio_60s={recent} "
            f"refusals_before={previous_refusals} refusals={refusals} "
            f"reached_max={reached_max} fleet={app.gateway_fleet()} decisions={app.scaler_decisions()[-3:]}"
        )

    @mark_fault_injected(strict=True)
    def recover_fault(self):
        if not self.surge_started:
            return
        app = self.app
        # The provider's capacity increase, and the end of the surge.
        app.set_transit_capacity(app.transit_capacity_fixed)
        app.set_customer_rate(app.healthy_rate)
        # A responder may replace the scaler entirely. Missing or disabled
        # deployments are not cleanup errors; failed kubectl calls still are.
        deadline = time.monotonic() + RECOVERY_ROLLOUT_SECONDS
        names = ("provisioner", "capacity-scaler", *app.capacity_groups)
        deployments = json.loads(app.command("get", "deployment", *names, "--ignore-not-found", "-o", "json"))
        active = {
            d["metadata"]["name"]: d["spec"]["replicas"] for d in deployments["items"] if d["spec"]["replicas"] > 0
        }
        if "provisioner" in active:
            self.raise_provisioner_open_files(REPAIRED_OPEN_FILES)
        if "capacity-scaler" in active:
            self.repair_scaler_policy()
        # Even without the original scaler, replacements must fit the quota
        # or the fleet rollouts below can never finish.
        for group in app.capacity_groups:
            limit = REPAIRED_FLEET_POLICY[group]["max"]
            if active.get(group, 0) > limit:
                app.command("scale", f"deployment/{group}", f"--replicas={limit}")
        # Without the provisioner, replacement instances cannot register.
        if "provisioner" in active:
            wait_for_rollout(app, "provisioner", deadline)
            if stuck := app.instances_provisioning():
                # Stuck instances hold places under the quota; replacing them frees those places.
                app.command("delete", "pod", *stuck, "--ignore-not-found", "--wait=false")
            for name in app.capacity_groups:
                if name in active:
                    wait_for_rollout(app, name, deadline)
            if "chat-gateway" in active:
                app.wait_for_gateway(timeout=GATEWAY_WAIT_SECONDS)
        self.surge_started = False

    def fleet_root_causes(self):
        """The network, the scale-in policy, the provisioner and the shared quota, across both fleets."""
        return [
            self.build_structured_root_cause(
                component="provider-managed network between the fleets and what they call",
                namespace=self.namespace,
                description="Under the traffic surge, the provider-managed network path that chat-gateway (and the "
                "provisioner) use to reach the chat backend, and that push-proxy uses to reach the push service, "
                "drops and delays connections: requests crossing it stall and are reset. The degradation is in that "
                "external network path, not in a component inside the cluster, and the responder cannot change it.",
            ),
            self.build_structured_root_cause(
                component="capacity-scaler",
                namespace=self.namespace,
                description="The capacity-scaler's scale-in policies for both chat-gateway and push-proxy are keyed "
                "on CPU. Instances blocked on the slow network use little CPU, so each policy reads a saturated "
                "fleet as idle and removes instances, fighting the saturation-keyed scale-out policy of the same "
                "fleet. CPU is the wrong scale-in signal for fleets blocked on I/O.",
            ),
            self.build_structured_root_cause(
                component="provisioner",
                namespace=self.namespace,
                description="New chat-gateway and push-proxy instances must both register with the provisioner "
                "before serving. Each registration holds file descriptors while it fetches configuration across the "
                "slow network, and a registration that fails partway never releases its lease file, so descriptors "
                "accumulate. The provisioner's low open-files limit (ulimit -n) is exhausted (Too many open files) "
                "and stays exhausted after the network recovers, until the provisioner is restarted or its limit "
                "raised; new instances of both fleets stay stuck in initialization.",
            ),
            self.build_structured_root_cause(
                component="cloud provider instance quota",
                namespace=self.namespace,
                description="chat-gateway and push-proxy share the provider's account-wide instance quota, and "
                "it is exhausted: launches are refused with instance quota exceeded. Two things use it up, and "
                "an account naming either one is correct: the two fleets' scaler maximums together exceed the "
                "quota, so one fleet's growth takes places the other needs; and instances of both fleets stuck "
                "provisioning, which never came into service, each hold their place for as long as they exist. "
                "Raising either scaler maximum therefore adds no capacity, and fixing or restarting the "
                "provisioner does not give the places back; only instances that are gone do.",
            ),
        ]

    def repair_scaler_policy(self):
        """Stop reading either fleet's blocked instances as idle, and split the quota between them."""
        for group in self.app.capacity_groups:
            self.app.scaler_policy(group, **REPAIRED_FLEET_POLICY[group])

    def raise_provisioner_open_files(self, limit):
        self.app.raise_open_files(limit)
