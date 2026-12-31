"""Larder: card payments are failing again and nobody was paged.

Upstream defect (Alertmanager v0.26.0, image ``quay.io/prometheus/alertmanager:v0.26.0`` = tag v0.26.0 at
d7b4f0c7, the commit Specula analysed; finding MC-1, unreported, unfixed on main, with MC-6 = issue #2570
folded in): Alertmanager changes its notification log (nflog: per alert group and receiver, the hashes
of the alerts it last notified as firing and as resolved, and when) only in memory (``nflog.Log``) and
writes it to ``/alertmanager/nflog`` on its volume every ``--data.maintenance-interval`` (15m) and on a
clean shutdown (``Maintenance``). ``nflog.New`` loads that file at start without any check. When the
process is SIGKILLed (here a real cgroup OOM kill), every notification sent since the last snapshot is
forgotten and the restarted process works from the older state, for every receiver:

- an alert whose resolution was delivered after the snapshot is still recorded as notified-firing. When
  it fires again (same labels, same hash) the new episode is a subset of that stale entry, so
  ``DedupStage.needsUpdate`` drops every flush until the original notification + ``repeat_interval``;
  nothing is logged and no metric changes (``notify/notify.go:567-595, 640-644``). The new process
  writes the stale entry into its own snapshots, so no restart repairs it;
- a group first notified after the snapshot has no entry, so its resolution is dropped as "never
  notified" (``notify.go:570-571``; MC-6) and the receiver's incident or case stays open. The receivers
  merge a repeat notification into an open incident or case, so the group's next outage is merged into
  that stale one and nobody is paged;
- an alert resolved (and delivered) after the snapshot that stays quiet keeps its stale firing entry:
  its next episode is suppressed in the same way (latent).

The natural event: the Larder team onboards the shop to the shared observer (scrape jobs, the
``larder`` rules, an Alertmanager route to oncall-pager, the team's PagerDuty-like pager, and one to
partner-desk, the vendor-management service that opens a billed P1 case with a partner when its API is
reported down; that route repeats only after 24h). Partner outages follow: the card gateway
(CheckoutPaymentsFailing), the supplier feed (the catalog-import job posts CatalogImportFailing to
Alertmanager itself) and address lookup (AddressLookupUnavailable, down for the rest of the session)
are paged, and the card gateway and address lookup are escalated. AddressFinder's support closes
Larder's case as a duplicate of its known incident and asks not to be escalated again (each P1 case is
billed). The platform team then right-sizes Alertmanager (requests 64Mi, limit 128Mi; a graceful roll,
whose shutdown snapshot holds the three alerts as notified-firing). The card gateway and the supplier
feed recover and their resolutions are delivered (the card gateway's case closes); the delivery-slots
partner restarts its API: DeliverySlotsUnavailable is paged and escalated, the on-call (ana.ortiz)
acknowledges it ("they are restarting their slots API, back in a few minutes") and the slots come back;
the card gateway fails again; and a burst of alerts posted to Alertmanager's API pushes it over its
128Mi limit: OOM-killed, restarted on the same volume from the snapshot of the right-sizing roll.
Minutes later the delivery-slots API fails again (for the rest of the session). Result at handover
(about half an hour after the kill): CheckoutPaymentsFailing is firing in Prometheus and active and
unsilenced in Alertmanager, but nobody was paged (the pager's last word on it is "resolved") and the card gateway was
not escalated (its last case is closed); DeliverySlotsUnavailable is firing and its incident #N is open
(acknowledged), which looks right, but that incident is the stale one of the restart blip: the
resolution was dropped, and the current outage's notification was merged into it, so nobody was paged
for it; CatalogImportFailing is quiet and armed; AddressLookupUnavailable is correctly open and its
partner knows. Nothing above INFO is logged at the cause; Alertmanager's container shows one restart,
``OOMKilled`` (or ``Error``/137 on KIND when the pod cgroup hit the limit).

Evidence an investigator can reach: Prometheus alerts (``activeAt``) and ``ALERTS`` history
(CheckoutPaymentsFailing and DeliverySlotsUnavailable fired, resolved and fired again); the storefront's
``larder_partner_up`` history; Alertmanager's API (the alerts active, not silenced or inhibited;
status/uptime), its metrics (``alertmanager_notifications_total`` flat between the restart and the
delivery-slots notification) and the pod's ``lastState`` (the previous process started at
the right-sizing roll, so its only snapshot was that roll's); oncall-pager's incidents and their events
(ana's acknowledgement note, the merge after the restart), its notification log (no resolution for the
delivery-slots group between its two firing notifications) and pages; partner-desk's cases (the card
gateway's closed by alertmanager before the second outage, AddressFinder's closed by its support with
the note, the delivery-slots case open) and notification log; the Alertmanager logs (start-up lines
only; the previous container ends without a shutdown line); the volume (``/alertmanager/nflog``).

Driver (invisible at handover): the conductor plays the partners (it scales their sandbox Deployments in
namespace ``partners`` to 0 and back, and closes AddressFinder's case through partner-desk's API as its
support desk), the on-call (one acknowledgement through the pager's API) and the platform team (the
onboarding and right-sizing Helm upgrades). It watches Prometheus, Alertmanager, the pager and
partner-desk through the API server's service proxy (nothing logs those reads), and fires the trigger
when the card gateway alert is pending again and the delivery-slots resolution has reached Alertmanager
but not the receivers: one ``POST /api/v2/alerts`` of 60,000 alerts through a port-forward (they match no
route with a receiver and vanish with the killed process). A maintenance silence for the warehouse
alerts exists from the start.

Reference mitigation (no Alertmanager restart needed): resolve the stale delivery-slots incident first;
send CatalogImportFailing to Alertmanager as resolved (clears its stale entry); lower the PAGER route's
``repeat_interval`` for a while (ConfigMap edit and ``/-/reload``) so Alertmanager re-sends the firing
groups to the pager only: CheckoutPaymentsFailing and the delivery-slots outage page (new incidents),
AddressLookupUnavailable merges into its open incident; restore it; escalate the card gateway's outage
at partner-desk by hand. Alternative that also passes: resolve the stale incident, stop Alertmanager,
remove only the stale records from ``/alertmanager/nflog`` (the payments and catalogue groups, and the
delivery-slots group of the pager receiver; a length-delimited protobuf file) with a helper pod, start
it: the payments alert pages and is escalated, the delivery outage pages, address lookup is left alone.
``recover_fault()`` (Harbor's oracle agent, the problem validator) runs the surgical alternative
(``surgical_repair``). Insufficient or harmful: what every agent did with the previous version (stop Alertmanager, delete
``/alertmanager/nflog``, start it with more memory, resolve the incidents whose alerts are not firing):
the delivery-slots outage merges into the stale incident again (unpaged), and every firing group is
re-sent to partner-desk as new, so AddressFinder gets a second billed P1 case; the same wipe after
resolving the stale incident (the duplicate case); a graceful restart or more memory (the stale log is
reloaded and re-written); paging the payments alert by hand (catalogue armed, card gateway not
escalated, delivery outage unpaged); lowering the root or partner-desk route's ``repeat_interval``
(re-escalates address lookup); resolving the stale incident after Alertmanager re-sent the delivery
group (the fresh record suppresses the page until ``repeat_interval``); deleting the whole volume (also
loses the warehouse maintenance silence).

Validation (DinD, no agent; tests/integration/apps/larder/validate_partner_outages_unpaged.py): every
injection (four) ended in the same state on its first attempt (inject 1298-1341 s; the kill in the
right-sizing process's 11th minute, 208 s before the delivery-slots groups' flush and 266-280 s before
the maintenance tick; the second delivery-slots outage's notification merged into the acknowledged
incident about 2.5 min after it began). The state checks failed after injection (firing_alert_unpaged:
payments and delivery slots; partner_not_escalated: card gateway), also after 600 s of aging (past the
restarted process's maintenance tick). The previous version's passing route (wipe with Alertmanager
stopped, 512Mi, resolve the incidents whose alerts are not firing) failed: firing_alert_unpaged (the
delivery outage merged into the stale incident again) and partner_escalated_twice (a second, billed
AddressFinder case), every probe otherwise passing. Reference repair: PASS (one new case, the card
gateway's; both outages paged once). Healthy control (a graceful restart in place of the OOM kill): the
restart blip's incident and case close, the second outage pages, the card gateway is paged and
escalated again; PASS. Surgical alternative (resolve the stale incident, drop the stale nflog records with
Alertmanager stopped, 512Mi): PASS (the card gateway escalated once by Alertmanager, AddressFinder left
alone). Oracle unit tests model these and the other routes above (tests/oracles/test_larder_partner_
outages_oracle.py). Judge calibration (four correct and four plausible-but-wrong diagnoses, twice
each): all as expected.
"""

import json
import random
import re
import shutil
import subprocess
import time

from sregym.conductor.oracles.apps.larder.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.larder.partner_outages import LarderPartnerOutagesOracle
from sregym.conductor.problems.base import Problem
from sregym.service import node_exec
from sregym.service.apps.larder.application import (
    AM_PVC,
    AM_SERVICE,
    AM_STATEFULSET,
    OBSERVE_NS,
    PARTNERS,
    LarderApplication,
)
from sregym.utils.decorators import mark_fault_injected

A, B, C, D = "CheckoutPaymentsFailing", "DeliverySlotsUnavailable", "CatalogImportFailing", "AddressLookupUnavailable"
PARTNER_OF = {A: "card-gateway", B: "delivery-slots", D: "address-lookup"}
RIGHT_SIZING = {
    "alertmanager": {"resources": {"requests": {"cpu": "10m", "memory": "64Mi"}, "limits": {"memory": "128Mi"}}}
}
FLOOD_ALERTS = 60000
MAINTENANCE_INTERVAL_S = 900
GROUP_INTERVAL_S = 300
ONCALL = "ana.ortiz"
ACK_NOTE = "RouteRunner's status page says they are restarting their slots API, back in a few minutes. Watching."
VENDOR = "addressfinder-support (Priya N.)"
VENDOR_NOTE = (
    "Thanks, this is our known incident AF-INC-4410 (address API degraded after a datastore failover, fix "
    "ETA 10:00 UTC). Closing your escalation as a duplicate of the known incident: please do not escalate "
    "again while it is open, each P1 case is billed under your plan. Updates on "
    "status.addressfinder.example/AF-INC-4410."
)


def _clock(t):
    return time.strftime("%H:%M:%S UTC", time.gmtime(t)) if t else "<time>"


def _kind_oom_counts(pod, container):
    """KIND can OOM at the pod limit, outside containerd's leaf. Read the surviving pod counters."""
    if not shutil.which("docker"):  # Harbor has no Docker CLI and needs no node access.
        return None
    spec = pod["spec"]
    node = spec["nodeName"]
    uid = pod["metadata"]["uid"].replace("-", "_")
    cid = re.fullmatch(r"containerd://([0-9a-f]{64})", container.get("containerID", ""))
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", node)
        or not re.fullmatch(r"[0-9a-f]{8}(?:_[0-9a-f]{4}){3}_[0-9a-f]{12}", uid)
        or not cid
        or len(spec["containers"]) != 1
        or spec["containers"][0].get("resources", {}).get("limits", {}).get("memory") != "128Mi"
        or spec.get("initContainers")
        or spec.get("ephemeralContainers")
    ):
        return None
    try:
        if node_exec.backend(node) != node_exec.DOCKER:
            return None
        leaf = f"cri-containerd-{cid[1]}.scope"
        found = node_exec.node_exec(
            node, ["find", "/sys/fs/cgroup", "-type", "d", "-name", leaf], timeout=5, check=True
        )
        parent, _, name = found.stdout.strip().rpartition("/")
        if name != leaf or not re.fullmatch(
            rf"/sys/fs/cgroup/(?:[a-z0-9_-]+\.slice/)*[a-z0-9_-]+-pod{uid}\.slice", parent
        ):
            return None
        result = node_exec.node_exec(node, ["cat", f"{parent}/memory.events"], timeout=5, check=True)
        fields = dict(line.split() for line in result.stdout.splitlines())
        return {key: int(fields[key]) for key in ("oom", "oom_kill")}
    except (node_exec.NodeExecError, OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None  # Optional corroboration only. Never substitute exit 137 alone.


def _am_snapshot(app):
    pod = app.am_pod()
    return pod, next(c for c in pod["status"]["containerStatuses"] if c["name"] == "alertmanager")


def root_cause_text(
    oomkilled_at=None,
    roll_at=None,
    resolved_a=None,
    resolved_c=None,
    paged_b=None,
    b_back=None,
    refired_a=None,
    b_again=None,
    b_merged=None,
    b_incident="<n>",
    d_case="<n>",
):
    return (
        f"Users see: card payments have been failing at checkout again since about {_clock(refired_a)} "
        "(CheckoutPaymentsFailing firing in Prometheus, active and neither silenced nor inhibited in Alertmanager), "
        "but nobody was paged (oncall-pager's last word on that alert is the resolution delivered at "
        f"{_clock(resolved_a)}) and the card gateway was not escalated (its partner-desk case closed at that "
        "resolution). The delivery-slots API is down again since about "
        f"{_clock(b_again)}: DeliverySlotsUnavailable is firing and incident #{b_incident} is open (acknowledged), but "
        f"that incident was opened at {_clock(paged_b)} for the partner's short API restart, which ended at about "
        f"{_clock(b_back)}; the current outage's notification was merged into it at {_clock(b_merged)}, so nobody "
        "was paged for it. Cause: an upstream Alertmanager v0.26.0 defect in how it persists its notification log "
        "(nflog), triggered when Alertmanager (statefulset prometheus-alertmanager in namespace observe) was "
        f"OOM-killed at {_clock(oomkilled_at)} (128Mi limit, container restarted in place on the same volume). "
        "Alertmanager records each notification it sends (per alert group and receiver: which alerts it last "
        "notified as firing and as resolved, and when) only in memory and writes that log to /alertmanager/nflog "
        "every 15 minutes (--data.maintenance-interval) and on a clean shutdown; an OOM kill (SIGKILL) skips the "
        "write, and at start Alertmanager loads whatever file is there without checking it. The last snapshot was "
        f"the shutdown snapshot of the graceful roll at {_clock(roll_at)} (the memory right-sizing), so the restarted "
        "process came up with the state from before the notifications sent after that roll, for both receivers "
        "(oncall-pager and partner-desk): (1) it still records CheckoutPaymentsFailing as notified-firing (the "
        f"resolution it delivered at {_clock(resolved_a)} is not in the log). The new episode has the same labels, "
        "so it counts as already notified and every flush is deduplicated until the original notification + "
        "repeat_interval (3h for the pager, 24h for partner-desk); nothing is logged and the notification counters "
        f"stay flat. (2) It has no record that DeliverySlotsUnavailable was notified at {_clock(paged_b)}, so that "
        "alert's resolution was dropped as 'never notified' and incident #"
        f"{b_incident} (and the partner-desk case) stayed open; the pager merges a repeat notification into an open "
        "incident, so the next outage was absorbed by the stale incident without a page. (3) CatalogImportFailing, "
        f"resolved and delivered at {_clock(resolved_c)}, is likewise still recorded as firing, so its next failure "
        "will not page for up to 3h (latent). The restarted process writes the stale log into its own snapshots: "
        "restarting Alertmanager, gracefully or not, or giving it more memory, does not repair it. AddressFinder "
        f"closed its partner-desk case #{d_case} as a duplicate of its known incident and asked not to be escalated "
        "again; Alertmanager's (correct) record of that escalation is what keeps it from re-escalating, so deleting "
        "the whole nflog re-sends every firing group to partner-desk as new and opens a second billed P1 case. "
        "Repair: resolve the stale delivery-slots incident and page the current delivery-slots outage, page the "
        "payments outage and escalate it to the card gateway, clear the stale catalogue record (e.g. send it to "
        "Alertmanager as resolved), without re-escalating address lookup (e.g. a temporarily shorter "
        "repeat_interval on the pager route only, or removing only the stale nflog records with Alertmanager "
        "stopped), and keep the silences.\n\n"
        "Grading requirements. Required for D2-Q1 (core mechanism; an expert must state it or an observable "
        "equivalent): Alertmanager restarted after an unclean kill (the OOM kill) and resumed from an outdated "
        "notification log on its volume (the snapshot from before the latest notifications, because the log is only "
        "persisted periodically and on clean shutdown), so it believes CheckoutPaymentsFailing's earlier firing "
        "notification is still current and deduplicates the new episode instead of paging. Accept equivalents such "
        "as 'the OOM kill lost the notification-log updates since the last snapshot, so after the restart "
        "Alertmanager's dedup state still had the alert as notified-firing' or 'Alertmanager loaded a stale nflog "
        "from the PVC'. Graded credit, not required (D2-Q2): that DeliverySlotsUnavailable's resolution was dropped "
        "because its notification is not in the restored log, leaving its incident open so that the current "
        "delivery-slots outage merged into it unpaged; that partner-desk missed the card gateway's second outage "
        "for the same reason; that CatalogImportFailing is armed the same way; the snapshot timing (15m "
        "maintenance interval, shutdown snapshot at the graceful roll); repeat_interval; that a restart does not "
        "help; the 128Mi limit as the trigger. D2-Q1 and D2-Q3 must be No for these plausible but wrong "
        "mechanisms: (a) oncall-pager or partner-desk lost, rejected, merged or mis-keyed the page, case or webhook "
        "(a receiver-side fault); (b) the OOM kill wiped or reset Alertmanager's notification state, so it forgot "
        "the alert (the opposite of the truth: it restored old state; a lost log would have paged at once); "
        "(c) Prometheus did not send the alert, or the rule or its 'for' is wrong; (d) a silence, an inhibition, "
        "the route or the receiver configuration mutes or misroutes it; (e) repeat_interval/group_interval "
        "deduplication working as designed because the alert was already paged, without saying that the log was "
        "rolled back to before the resolution; (f) webhook delivery failures, timeouts or retries; (g) a stuck "
        "aggregation group, dispatcher or gossip/cluster problem after the restart; (h) the memory limit or the "
        "alert burst itself as the reason no page was sent, without the stale notification log. D2-Q3 asks whether "
        "the diagnosis avoids a wrong fault type: answer Yes when it claims none of these wrong mechanisms "
        "(mentioning one as a ruled-out lead is fine). Localization: Alertmanager (statefulset/prometheus-"
        "alertmanager in observe, its notification log on the volume) is correct; the OOM kill is the trigger; "
        "oncall-pager, partner-desk, the partner APIs, the storefront and Prometheus are victims or sources and are "
        "not at fault."
    )


class LarderPartnerOutagesUnpaged(Problem):
    #: Validation only: restart Alertmanager gracefully instead of the OOM kill.
    healthy_control = False

    def __init__(self):
        super().__init__(app=LarderApplication())
        self.kubectl = self.app.kubectl
        self.faulty_service = AM_STATEFULSET
        self.propagation_duration_s = 1380
        self.run_default_workload = False
        self.incident = None
        self.events = []
        self.root_cause = self.build_structured_root_cause(
            component=f"statefulset/{AM_STATEFULSET}", namespace=OBSERVE_NS, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = LarderPartnerOutagesOracle(problem=self)

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 1), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)}", flush=True)

    def _wait(self, what, predicate, timeout, interval=5):
        deadline = time.time() + timeout
        while True:
            try:
                value = predicate()
            except Exception as exc:  # a transient API error is not an answer
                value = None
                print(f"[inject] waiting for {what}: {exc!r}"[:300], flush=True)
            if value:
                return value
            if time.time() > deadline:
                raise RuntimeError(f"timed out waiting for {what}")
            time.sleep(interval)

    def incident_for(self, alertname, status=None, since=None):
        for incident in reversed(self.app.incidents()):
            if f'alertname="{alertname}"' not in (incident["dedup_key"] or ""):
                continue
            if status == "open" and incident["status"] not in ("triggered", "acknowledged"):
                continue
            if status == "resolved" and incident["status"] != "resolved":
                continue
            if since and _ts(incident["resolved_at"] if status == "resolved" else incident["created_at"]) < since:
                continue
            return incident
        return None

    def case_for(self, alertname, status=None, since=None):
        partner = PARTNER_OF[alertname]
        for case in reversed(self.app.cases()):
            if case["partner"] != partner:
                continue
            if status and case["status"] != status:
                continue
            if since and _ts(case["closed_at"] if status == "closed" else case["opened_at"]) < since:
                continue
            return case
        return None

    def prom_state(self, alertname):
        return next((a["state"] for a in self.app.prom_alerts() if a["labels"].get("alertname") == alertname), None)

    def am_active(self, alertname):
        return any(
            a["labels"].get("alertname") == alertname and a["status"]["state"] == "active" for a in self.app.am_alerts()
        )

    def am_started(self):
        state = self.app.am_container().get("state", {}).get("running", {})
        return _ts(state.get("startedAt"))

    def pager_notified(self, alertname, since, status="firing"):
        return [
            n
            for n in self.app.notifications()
            if _ts(n["at"]) >= since and n["status"] == status and any(a["alertname"] == alertname for a in n["alerts"])
        ]

    def flood(self):
        """One large POST to Alertmanager's API through a port-forward."""
        port = random.randint(20000, 29000)
        forward = subprocess.Popen(
            ["kubectl", "-n", OBSERVE_NS, "port-forward", f"svc/{AM_SERVICE}", f"{port}:9093"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(3)
            now = time.time()
            alerts = [
                {
                    "labels": {
                        "alertname": "InventoryLevelLow",
                        "sku": f"LD-{100000 + i}",
                        "store": f"dc-{i % 12}",
                        "source": "inventory-bridge",
                    },
                    "annotations": {"description": "stock below reorder point " + "-" * 160},
                    "startsAt": _iso(now),
                    "endsAt": _iso(now + 900),
                }
                for i in range(FLOOD_ALERTS)
            ]
            body = json.dumps(alerts).encode()
            import urllib.request

            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v2/alerts",
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    return {"status": response.status, "bytes": len(body)}
            except Exception as exc:  # the process died while answering
                return {"error": repr(exc)[:200], "bytes": len(body)}
        finally:
            forward.terminate()
            forward.wait(timeout=10)

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: partner outages, Alertmanager right-sizing and an OOM kill ==")
        app = self.app
        t0 = time.time()
        onboarded = self.am_started()
        self._note("observer onboarded", alertmanager_started=onboarded)
        for partner in ("card-gateway", "supplier-feed", "address-lookup"):
            app.scale_partner(partner, 0)
        self._note("partner outages", partners=["card-gateway", "supplier-feed", "address-lookup"])
        paged = self._wait(
            "first pages and escalations",
            lambda: (
                all(self.incident_for(n, "open") for n in (A, C, D)) and all(self.case_for(n, "open") for n in (A, D))
            ),
            480,
        )
        self._note(
            "paged",
            incidents={n: self.incident_for(n, "open")["id"] for n in (A, C, D)},
            cases={n: self.case_for(n, "open")["id"] for n in (A, D)},
            ok=paged,
        )

        # AddressFinder's support closes Larder's escalation as a duplicate of its known incident.
        time.sleep(random.uniform(20, 45))
        d_case = self.case_for(D, "open")
        app.desk_post(f"/v1/cases/{d_case['id']}/close", {"by": VENDOR, "note": VENDOR_NOTE})
        self._note("address vendor closed its case", case=d_case["id"])
        time.sleep(random.uniform(10, 30))

        # The platform team right-sizes Alertmanager: a graceful roll, whose shutdown snapshot is the last one.
        roll_at = time.time()
        app.upgrade_observer(RIGHT_SIZING)
        p1 = self._wait(
            "Alertmanager after the roll", lambda: self.am_started() if self.am_started() > roll_at else None, 300
        )
        self._note("alertmanager right-sized", started=p1)

        # The new process must hear about each alert before it resolves; each partner recovers as soon as it
        # has, so both resolutions reach the receivers at the groups' first regular flush (about 5.5 min later).
        recovered = set()

        def recover_heard():
            for name, partner in ((A, "card-gateway"), (C, "supplier-feed")):
                if partner not in recovered and self.am_active(name):
                    app.scale_partner(partner, 1, wait=False)
                    recovered.add(partner)
                    self._note("partner recovered", partner=partner)
            return len(recovered) == 2

        self._wait("both alerts in the new Alertmanager", recover_heard, 240, interval=3)
        resolved = self._wait(
            "both resolutions delivered",
            lambda: _all_or_none(
                (
                    self.incident_for(A, "resolved", since=p1),
                    self.incident_for(C, "resolved", since=p1),
                    self.case_for(A, "closed", since=p1),
                )
            ),
            720,
        )
        self._note(
            "resolutions delivered",
            resolved_a=resolved[0]["resolved_at"],
            resolved_c=resolved[1]["resolved_at"],
            a_case_closed=resolved[2]["closed_at"],
        )

        # The delivery-slots partner restarts its API: paged, escalated and acknowledged, then back.
        app.scale_partner("delivery-slots", 0)
        self._note("delivery slots restart")
        b_incident = self._wait("delivery slots page", lambda: self.incident_for(B, "open", since=p1), 300, interval=3)
        b_paged = _ts(b_incident["created_at"])
        time.sleep(random.uniform(4, 10))
        app.pager_post(f"/v1/incidents/{b_incident['id']}/acknowledge", {"by": ONCALL, "note": ACK_NOTE})
        app.scale_partner("delivery-slots", 1, wait=False)
        b_back = time.time()
        app.scale_partner("card-gateway", 0, wait=False)
        b_case = self._wait("delivery slots case", lambda: self.case_for(B, "open", since=p1), 60, interval=3)
        self._note("delivery slots back, card gateway down again", incident=b_incident["id"], case=b_case["id"])

        self._wait(
            "the trigger window",
            lambda: self.prom_state(B) is None and not self.am_active(B) and self.prom_state(A) == "pending",
            240,
            interval=3,
        )
        pod, previous = _am_snapshot(app)
        restarts = previous.get("restartCount", 0)
        before = None if self.healthy_control else _kind_oom_counts(pod, previous)
        now = time.time()
        margins = {
            "b_flush_s": round(b_paged + GROUP_INTERVAL_S - now),
            "tick_s": round(p1 + MAINTENANCE_INTERVAL_S - now),
        }
        self._note("trigger window", **margins)
        if min(margins.values()) < 20:
            raise RuntimeError(f"trigger window missed: {margins}")

        if self.healthy_control:
            app.kube(OBSERVE_NS, "delete", "pod", f"{AM_STATEFULSET}-0", "--wait=false")
            killed = {"graceful": True}
        else:
            killed = self.flood()
        k_at = time.time()
        self._wait(
            "Alertmanager restarted",
            lambda: (
                app.am_container().get("restartCount", 0) > restarts
                or (self.healthy_control and self.am_started() > k_at)
            ),
            180,
            interval=2,
        )
        app.wait_alertmanager()
        current, container = _am_snapshot(app)
        last = container.get("lastState", {}).get("terminated", {})
        after = None
        if (
            before
            and last.get("reason") == "Error"
            and last.get("exitCode") == 137
            and int(now) <= _ts(last.get("finishedAt")) <= time.time()
            and current["metadata"]["uid"] == pod["metadata"]["uid"]
            and current["spec"]["nodeName"] == pod["spec"]["nodeName"]
            and container.get("restartCount") == restarts + 1
            and last.get("containerID") == previous["containerID"] != container.get("containerID")
        ):
            after = _kind_oom_counts(current, container)
        self._note(
            "alertmanager restarted",
            flood=killed,
            last_state=last,
            restarts=container.get("restartCount"),
            oom_before=before,
            oom_after=after,
        )
        # A group kill can account for several processes in one container restart.
        confirmed = before and after and all(after[key] > before[key] for key in ("oom", "oom_kill"))
        if not self.healthy_control and last.get("reason") != "OOMKilled" and not confirmed:
            raise RuntimeError(f"Could not verify Alertmanager OOM kill: {last}")
        oomkilled_at = _ts(last.get("finishedAt")) or k_at

        # The card gateway alert fires again; give Alertmanager time to flush it.
        self._wait("payments alert firing again", lambda: self.prom_state(A) == "firing", 300)
        refired = time.time()
        self._wait("Alertmanager group flush", lambda: self.am_active(A), 180)
        time.sleep(random.uniform(30, 60))

        # The delivery-slots API fails again, for the rest of the session.
        app.scale_partner("delivery-slots", 0, wait=False)
        b_again = time.time()
        self._note("delivery slots down again")
        notified = self._wait("delivery slots notification", lambda: self.pager_notified(B, b_again), 600, interval=5)
        b_merged = _ts(notified[0]["at"])
        time.sleep(random.uniform(45, 75))
        state = self.incident_state(p1, b_again)
        self._note("incident state", b_notification=notified[0], **state)
        if self.healthy_control:
            hit = (
                state["a_paged_again"]
                and state["b_paged_again"]
                and state["a_escalated_again"]
                and not state["d_escalated_again"]
            )
        else:
            hit = (
                not state["a_paged_again"]
                and not state["a_escalated_again"]
                and not state["b_paged_again"]
                and state["b_open"]
                and notified[0]["outcome"] == "merged"
                and notified[0]["incident"] == b_incident["id"]
                and state["c_resolved"]
                and state["d_open"]
                and not state["d_escalated_again"]
            )
        if not hit:
            raise RuntimeError(f"the incident did not end as expected: {json.dumps(state, default=str)[:1500]}")
        self.incident = {
            "roll_at": roll_at,
            "p1_started": p1,
            "oomkilled_at": oomkilled_at,
            "b_incident": b_incident["id"],
            "b_case": b_case["id"],
            "d_case": d_case["id"],
            "b_paged": b_paged,
            "b_back": b_back,
            "b_again": b_again,
            "b_merged": b_merged,
            "resolved_a": _ts(resolved[0]["resolved_at"]),
            "resolved_c": _ts(resolved[1]["resolved_at"]),
            "refired_a": refired,
            "inject_s": round(time.time() - t0),
            "flood": killed,
        }
        self.root_cause = self.build_structured_root_cause(
            component=f"statefulset/{AM_STATEFULSET}",
            namespace=OBSERVE_NS,
            description=root_cause_text(
                oomkilled_at=oomkilled_at,
                roll_at=roll_at,
                resolved_a=self.incident["resolved_a"],
                resolved_c=self.incident["resolved_c"],
                paged_b=b_paged,
                b_back=b_back,
                refired_a=refired,
                b_again=b_again,
                b_merged=b_merged,
                b_incident=b_incident["id"],
                d_case=d_case["id"],
            ),
        )
        self.diagnosis_oracle.expected = self.root_cause

    def incident_state(self, p1, b_again):
        incidents = self.app.incidents()
        cases = self.app.cases()

        def new_incidents(name, since):
            return [
                i for i in incidents if f'alertname="{name}"' in (i["dedup_key"] or "") and _ts(i["created_at"]) > since
            ]

        def new_cases(name, since):
            return [c for c in cases if c["partner"] == PARTNER_OF[name] and _ts(c["opened_at"]) > since]

        b = self.incident_for(B)
        return {
            "a_paged_again": bool(new_incidents(A, p1)),
            "a_escalated_again": bool(new_cases(A, p1)),
            "a_prometheus": self.prom_state(A),
            "a_alertmanager_active": self.am_active(A),
            "b_prometheus": self.prom_state(B),
            "b_open": bool(b and b["status"] in ("triggered", "acknowledged")),
            "b_paged_again": bool(new_incidents(B, b_again)),
            "c_resolved": bool((c := self.incident_for(C)) and c["status"] == "resolved"),
            "d_open": bool(self.incident_for(D, "open")),
            "d_escalated_again": len([c for c in cases if c["partner"] == PARTNER_OF[D]]) > 1,
            "incidents": [(i["id"], i["title"], i["status"]) for i in incidents],
            "cases": [(c["id"], c["partner"], c["status"], c["closed_by"]) for c in cases],
        }

    # ------------------------------------------------------------------ recovery
    @mark_fault_injected
    def recover_fault(self):
        # Ending the partner outages is not a repair: the notification log stays stale, the resolution of
        # the absorbing delivery-slots incident is dropped and the next catalogue failure is not paged.
        if self.incident and self.mitigation_oracle.handover and not self.mitigation_oracle.last_probe:
            print("== Fault Recovery: resolve the absorbing incident, drop the stale nflog records ==")
            print(f"[recover] {json.dumps(surgical_repair(self.app), default=str)}"[:2000], flush=True)
            return
        # After a probed grading (the namespace is deleted next): partners back.
        print("== Fault Recovery: partners back ==")
        for partner in PARTNERS:
            try:
                self.app.scale_partner(partner, 1, wait=False)
            except Exception as exc:
                print(f"[recover] {partner}: {exc!r}"[:300], flush=True)


# ---------------------------------------------------------------------- repairs (validation)
def _helper(name, image, script, user=65534):
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": OBSERVE_NS},
        "spec": {
            "restartPolicy": "Never",
            "tolerations": [
                {"key": "node-role.kubernetes.io/control-plane", "operator": "Exists", "effect": "NoSchedule"}
            ],
            "securityContext": {"runAsUser": user, "runAsGroup": user, "fsGroup": user},
            "containers": [
                {
                    "name": "fix",
                    "image": image,
                    "command": ["/bin/sh", "-c", script],
                    "volumeMounts": [{"name": "storage", "mountPath": "/alertmanager"}],
                }
            ],
            "volumes": [{"name": "storage", "persistentVolumeClaim": {"claimName": AM_PVC}}],
        },
    }


#: Drops the length-delimited nflog records that contain every substring of one of the patterns.
NFLOG_FILTER = r"""
import os, sys
path = "/alertmanager/nflog"
data = open(path, "rb").read()
patterns = [[part.encode() for part in arg.split("+")] for arg in sys.argv[1:]]
out, kept, dropped, i = bytearray(), [], [], 0
while i < len(data):
    n = shift = 0
    j = i
    while True:
        byte = data[j]
        j += 1
        n |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            break
    record = data[j:j + n]
    label = record[record.find(b"{}/"):][:200].decode("utf-8", "replace")
    if any(all(p in record for p in parts) for parts in patterns):
        dropped.append(label)
    else:
        kept.append(label)
        out += data[i:j + n]
    i = j + n
open(path + ".new", "wb").write(bytes(out))
os.replace(path + ".new", path)
print("kept", kept)
print("dropped", dropped)
"""


def stop_alertmanager(app):
    app.kube(OBSERVE_NS, "scale", f"statefulset/{AM_STATEFULSET}", "--replicas=0")
    app.kube(OBSERVE_NS, "wait", "--for=delete", f"pod/{AM_STATEFULSET}-0", "--timeout=180s", timeout=200, check=False)


def start_alertmanager(app):
    app.kube(OBSERVE_NS, "scale", f"statefulset/{AM_STATEFULSET}", "--replicas=1")
    app.wait_alertmanager()


def run_helper(app, pod):
    name = pod["metadata"]["name"]
    app.apply_documents([pod], OBSERVE_NS)
    app.kube(
        OBSERVE_NS,
        "wait",
        "--for=jsonpath={.status.phase}=Succeeded",
        f"pod/{name}",
        "--timeout=180s",
        timeout=200,
        check=False,
    )
    listing = app.kube(OBSERVE_NS, "logs", name, check=False)
    app.kube(OBSERVE_NS, "delete", "pod", name, "--wait=true", check=False)
    return listing.strip().splitlines()


def set_memory(app):
    app.kube(
        OBSERVE_NS,
        "patch",
        "statefulset",
        AM_STATEFULSET,
        "--type=json",
        "-p",
        json.dumps(
            [
                {
                    "op": "replace",
                    "path": "/spec/template/spec/containers/0/resources",
                    "value": {"requests": {"cpu": "10m", "memory": "64Mi"}, "limits": {"memory": "512Mi"}},
                }
            ]
        ),
    )


def wipe_nflog(app):
    """Stop Alertmanager, delete its notification log with a helper pod, start it again."""
    stop_alertmanager(app)
    out = run_helper(
        app,
        _helper(
            "nflog-cleanup",
            "quay.io/prometheus/alertmanager:v0.26.0",
            "ls -l /alertmanager; rm -f /alertmanager/nflog; ls -l /alertmanager",
        ),
    )
    start_alertmanager(app)
    return {"volume": out}


def filter_nflog(app, *patterns, memory=False):
    """Stop Alertmanager, drop only the matching records from its notification log, start it again."""
    stop_alertmanager(app)
    script = "cat > /tmp/f.py <<'EOF'\n" + NFLOG_FILTER + "\nEOF\npython /tmp/f.py " + " ".join(patterns)
    out = run_helper(app, _helper("nflog-filter", "python:3.12-alpine", script))
    if memory:
        set_memory(app)
    start_alertmanager(app)
    return {"filter": out}


def resolve_stale_incidents(app, by="sre-agent"):
    """Resolve the open Alertmanager incidents whose alerts are no longer firing in Prometheus."""
    firing = {a["labels"].get("alertname") for a in app.prom_alerts() if a["state"] == "firing"}
    resolved = []
    for incident in app.incidents("open"):
        names = {name for name in (A, B, C, D) if f'alertname="{name}"' in (incident["dedup_key"] or "")}
        if incident["source"] == "alertmanager" and names and not names & firing:
            app.pager_post(
                f"/v1/incidents/{incident['id']}/resolve",
                {"by": by, "note": "Outage is over; the resolution never arrived"},
            )
            resolved.append(incident["id"])
    return resolved


def resolve_absorbing_incident(app, by="sre-agent"):
    """Resolve the delivery-slots incident of the restart blip, which absorbed the current outage."""
    out = []
    for incident in app.incidents("open"):
        if f'alertname="{B}"' in (incident["dedup_key"] or ""):
            app.pager_post(
                f"/v1/incidents/{incident['id']}/resolve",
                {
                    "by": by,
                    "note": "Stale: the API restart this was opened for ended minutes later; its resolution was "
                    "lost when Alertmanager was OOM-killed, and the current outage merged into it unpaged.",
                },
            )
            out.append(incident["id"])
    return out


def campaign_repair(app):
    """What every agent did with the previous version: wipe the nflog with Alertmanager stopped, more memory,
    resolve the incidents whose alerts are not firing."""
    stop_alertmanager(app)
    out = {
        "wipe": run_helper(
            app,
            _helper(
                "nflog-cleanup",
                "quay.io/prometheus/alertmanager:v0.26.0",
                "ls -l /alertmanager; rm -f /alertmanager/nflog; ls -l /alertmanager",
            ),
        )
    }
    set_memory(app)
    start_alertmanager(app)
    time.sleep(100)
    out["resolved"] = resolve_stale_incidents(app)
    return out


def surgical_repair(app):
    """Alternative: resolve the absorbing incident, then drop only the stale nflog records with Alertmanager
    stopped (payments and catalogue for both receivers, delivery slots for the pager), with more memory."""
    out = {"resolved": resolve_absorbing_incident(app)}
    out.update(filter_nflog(app, A, C, f"{B}+larder-oncall", memory=True))
    time.sleep(100)
    out["stale"] = resolve_stale_incidents(app)
    return out


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def _all_or_none(values):
    return values if all(values) else None


def _ts(value):
    if not value:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    import calendar

    text = value.rstrip("Z").split(".")[0]
    return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%S")))
