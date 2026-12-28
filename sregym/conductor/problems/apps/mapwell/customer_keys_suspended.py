"""Mapwell: customers' API keys suspended for quota they never used.

This incident exercises Prometheus v2.47.2 (``quay.io/prometheus/prometheus:v2.47.2``, revision 3f3172cde).
Each head series
has a numeric reference (ref). ``chunks_head/`` stores every m-mapped head chunk with nothing but that ref
(tsdb/chunks/head_chunks.go); the labels of a ref live only in the WAL's series records. At start-up
``Head.Init`` loads the m-mapped chunks into a map keyed by ref (``loadMmappedChunks``, tsdb/head.go:808-881)
and then replays the WAL, attaching each ref's chunks to the series of the WAL series record with that ref,
with no label check (``resetSeriesWithMMappedChunks``, tsdb/head_wal.go:440-509). ``lastSeriesID`` is raised
only from WAL series records (head_wal.go:246-248). So when ``wal/`` is removed and ``chunks_head/`` is
left in place (the documented remedy for a WAL that will not replay, docs/storage.md:97-100, says nothing
about ``chunks_head/``), the first start finds chunks without owners, keeps their files, and hands out refs
from 1 again (``getOrCreate``, head.go:1608-1619) in the order the new series are created. At the next
ordinary restart the WAL now holds series records for those reissued refs, and every leftover chunk is
attached to whatever new series got its old ref: other series' samples appear in a series' history for the
time before the WAL loss, an inverted counter becomes a counter "reset", and ``increase()`` counts the
foreign samples. Chunks whose refs nobody has reissued yet stay on disk and are attached to the next new
series at every later restart (until the first head compaction, about 3 h after the WAL loss, deletes the
files). Nothing is logged above INFO.

Scenario (namespace ``mapwell``; times relative to the traffic simulator's start, which signs up a trial
customer every 8 minutes):

- The metering Prometheus (StatefulSet ``metrics``, 1 s scrape, Kubernetes pod discovery) creates the
  gateway's series in exposition order: customers sorted by name, three status codes each, then process
  metrics, then the scrape's report series.
- +2 min: the gateway is scaled to two replicas; the second pod's series follow the first pod's. kestrel-io,
  a trial customer far above the 2,000 requests/day trial quota, is suspended by the quota guard.
- +8 min: dunmore-studio signs up for a trial. +8.5 min: the gateway is scaled back to one replica (the
  newer pod goes). +10 min: support closes glasshouse-retail (the customer cancelled).
- +11 min (T1): the on-call stops Prometheus (scale to 0), removes ``wal/`` from the volume from a busybox pod
  and starts it again. The surviving gateway pod's series are created again in sorted order; dunmore-studio
  now sits where eastgate-freight was and glasshouse-retail is gone, so dunmore-studio, eastgate-freight and
  ferrous-maps get the refs that eastgate-freight, ferrous-maps and glasshouse-retail had.
- +13 min: audit is restarted (rollout restart). +16 min: orbitly signs up and hammers the API; the guard
  suspends it a minute later (legitimately, above its trial quota).
- About two minutes later (T2): the StatefulSet's memory request and limit are raised, which restarts
  Prometheus. The restart attaches the leftover chunks: dunmore-studio's series carry eastgate-freight's
  counter (about 10k requests before dunmore-studio existed), ferrous-maps' carry glasshouse-retail's (about
  12k), eastgate-freight's carry ferrous-maps', and orbitly's carry the second gateway pod's alder-logistics
  samples from before orbitly signed up. Within 30 s the guard suspends dunmore-studio (trial) and
  ferrous-maps (starter, 8,000 per day), whose real usage is far below their quotas.
- About two and a half minutes after T2: billing is redeployed (version 3.4.2). The incident then ages 18
  minutes before handover; new trial signups keep arriving every 8 minutes.

At handover: dunmore-studio's application gets 403 "api key suspended" for every request and ferrous-maps'
batch jobs fail every five minutes; the audit log shows a few hundred and about 1,500 requests. The second
gateway pod's chunks (and the pre-T1 series of dunmore-studio) are still on disk without owners: every
Prometheus restart attaches some of them to the series created since the previous start (the trial signups
after T2, a new gateway pod), and rivermint, which signed up before handover, would get the second pod's
eastgate-freight samples and be suspended.

Natural evidence: billing's events and quota checks (each victim's 24 h usage jumped right after the
Prometheus restart at T2, kestrel-io and orbitly crossed their quotas earlier), audit's per-second record,
the metering Prometheus' data (samples of dunmore-studio and orbitly before they signed up, eastgate-
freight's pre-T1 history looking like a batch customer, a counter reset for ferrous-maps at T1, while the
other customers' pre-T1 history on the surviving pod is their own), its /metrics and TSDB
status (``prometheus_tsdb_head_min_time`` before T1, head chunks), the volume (``wal/`` starts with segment
0 created at T1, ``chunks_head/000001`` is older), the pods' ages, the StatefulSet's revisions (memory
change at T2), Kubernetes events (the scale-down/up of metrics-0 and the metrics-debug pod at T1 for an hour)
and billing's, traffic's and Prometheus' logs (INFO only for the cause).

Plausible wrong explanations: the gateway attributes requests to the wrong customer after the signup/closure
(off-by-one in its customer table; the live counters and audit agree, only Prometheus' history before T1 is
wrong); a leaked or shared API key (audit shows the customer's few requests); a wrong guard query; the
memory change or an OOM corrupted the TSDB; relabeling or pod-IP reuse; a counter reset in the gateway.

Why the visible repairs fail: reinstating the customers leaves Prometheus serving other customers' samples
(and with the 24 h exemption the guard no longer re-suspends them, so it looks fixed); restarting Prometheus
re-attaches the same chunks and attaches more of them to the series created since (rivermint is then
suspended); removing ``wal/`` again, removing ``wal/`` and ``chunks_head/``, or wiping the volume loses
every sample since T1 (the only copy of the metering data since the WAL loss) and leaves refs to be reissued
again; deleting the visibly foreign samples with the admin API (which needs a restart with
``--web.enable-admin-api``, itself attaching more chunks) leaves the leftover chunk files, so the next
restart attaches them to the next new series; reinstating every suspended customer also reinstates
kestrel-io and orbitly, which really exceeded their quotas (and the exemption keeps them unthrottled).

Reference mitigation: stop Prometheus (scale the StatefulSet to 0), remove only ``chunks_head/`` from the
volume, and add an audit-derived OpenMetrics prefix for the whole audited seconds before the second that holds the first
post-loss sample (that second's earlier requests stay unmetered; claiming them would count the native counter's first
increment twice; the WAL since T1 is intact and replays every sample since T1 without the foreign chunks; the prefix
keeps the successful requests from before the WAL loss in each customer's 24-hour quota). Start Prometheus again, wait
until the guard runs on clean usage, then reinstate exactly the customers whose recorded requests (audit)
are below their quota (dunmore-studio, ferrous-maps and any trial suspended by a restart the agent made),
keeping kestrel-io and orbitly suspended. The support API would exempt reinstated keys from the guard for
24 hours, so the reference restores them without an exemption in one billing transaction. Other ways to clean the
head include deleting only the chunk file written before the WAL loss (``000001``), or removing ``chunks_head/``
inside the running container and then restarting the pod. The billing history still needs to be restored.

Remaining-quota update (2026-11-23): the head cleanup above is not a complete
accounting repair on its own. Replaying only the surviving WAL forgets successful
requests from before the WAL loss. Billing must still count those requests toward
each customer's remaining daily quota. An audit-derived prefix or audit-backed
billing can preserve that behavior; no particular reconstruction labels are required.
The validation results below predate this additional quota probe. The current recovery checks live in
``tests/integration/apps/mapwell/qualify_recovery.py``.

Validation (DinD on a 32-vCPU node, no agent; images cached: deploy about 1 minute, 3 on a fresh cluster;
injection 22-23 minutes, then the 18-minute ageing in the benchmark): five injected cycles and a
healthy one; the last four ran with the campaign's pod egress boundary active (Mapwell pods cannot reach the
internet; nothing is installed at start-up). In every injected cycle dunmore-studio and ferrous-maps were
suspended 30 s after the T2 restart, Prometheus logged no WARN or ERROR line, and the state-only oracle
failed (``foreign_samples``, ``suspended_below_quota``). Repairs that fail: a Prometheus restart (the 8
foreign series stay; after the full 18-minute ageing, with three trials signed up since T2, the same restart
attached the second replica's chunks to them, 17 foreign series, and the guard suspended rivermint);
reinstating the two visible customers (``foreign_samples``); reinstating every suspended customer (also
``active_over_quota`` for kestrel-io and orbitly); removing ``wal/`` and ``chunks_head/``, removing ``wal/``
again, or wiping the volume (``metering_data_lost``); and deleting every sample from before the WAL loss with
the admin API (restart with ``--web.enable-admin-api``, ``delete_series``, ``clean_tombstones``) with the
right key states, which passes the state checks but fails the recurrence probe (42 series of the probe's new
gateway pod carried the second replica's chunks). Repairs that pass the full oracle and probe: the reference
repair (twice, once also reinstating rivermint after a blind restart), removing only ``000001``, and removing
``chunks_head/`` inside the running container followed by a pod restart (after the admin-API attempt). The
healthy control (plain restarts at T1 and T2) passes the full oracle and probe: dunmore-studio and
ferrous-maps are never suspended, no series has foreign samples, kestrel-io and orbitly are suspended.

Driver (conductor only, ordinary operations): kubectl scale of the gateway (the newer pod gets a negative
``controller.kubernetes.io/pod-deletion-cost`` right before the scale-down, so the ReplicaSet removes it;
the annotation goes with the pod) and of the StatefulSet, a busybox pod with the Prometheus volume
(``sleep``, then ``rm -r /prometheus/wal`` through exec, then deleted), kubectl patch of the StatefulSet's
resources, a rollout restart of audit and a ``kubectl set env`` redeploy of billing, billing's support API to
close glasshouse-retail, and read-only queries through the API server's service proxy (Prometheus has no
query log). Signups come from the traffic simulator's own schedule.
"""

import hashlib
import json
import math
import time
import uuid
from collections import defaultdict

from sregym.conductor.oracles.apps.mapwell.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.mapwell.metering import MapwellMeteringOracle
from sregym.conductor.problems.base import Problem
from sregym.service.apps.mapwell.application import (
    GATEWAY,
    JOB,
    METRIC,
    METRICS,
    METRICS_POD,
    METRICS_PVC,
    NAMESPACE,
    USAGE_QUERY,
    MapwellApplication,
    parse_k8s_time,
)
from sregym.utils.decorators import mark_fault_injected

MINUTE = 60
SIGNUP_INTERVAL = 480
NEW_TRIAL = "dunmore-studio"
HEAVY_TRIAL = "orbitly"
ABUSIVE_TRIAL = "kestrel-io"
CLOSED = "glasshouse-retail"
VICTIMS = ("dunmore-studio", "ferrous-maps")
SHIFTED = ("dunmore-studio", "eastgate-freight", "ferrous-maps")


def hhmm(ts):
    return time.strftime("%H:%M:%S UTC", time.gmtime(ts)) if ts else "<time>"


def root_cause_text(t=None):
    t = t or {}
    return (
        "Users see: the API keys of dunmore-studio (trial) and ferrous-maps (starter) were suspended by billing's "
        f"quota guard at about {hhmm(t.get('victims_suspended'))} for exceeding their daily quota, so every request "
        "gets 403, although audit records only a few hundred and about 1,500 requests for them. The guard reads "
        "each customer's requests over 24 hours from the metering Prometheus (statefulset metrics, namespace "
        "mapwell), and that Prometheus now returns other series' samples in these customers' history before "
        f"{hhmm(t.get('wal_lost'))}. Cause: an upstream Prometheus v2.47.2 TSDB defect. At "
        f"{hhmm(t.get('wal_lost'))} the WAL directory was removed from the Prometheus volume while Prometheus "
        "was stopped, and chunks_head/ was left in place. The m-mapped head chunks in chunks_head/ carry only "
        "the numeric series reference (ref) of their series, whose labels lived only in the removed WAL. On "
        "start-up Prometheus kept those chunks as ownerless (their files were not deleted) and, because "
        "lastSeriesID is raised only from WAL series records, it reissued refs from 1 to the series it created "
        "next, in a different order (dunmore-studio, which signed up shortly before, now sorted where "
        "eastgate-freight was, and the closed glasshouse-retail was gone). At the next ordinary restart (the "
        f"memory change of the metrics StatefulSet at {hhmm(t.get('restart'))}) the WAL replay attached every "
        "leftover chunk to whichever new series now owned its old ref, with no label check: dunmore-studio's "
        "series received eastgate-freight's pre-WAL-loss counter, ferrous-maps' received glasshouse-retail's, "
        "eastgate-freight's received ferrous-maps', and orbitly's (signed up after the WAL loss) received the "
        "second gateway replica's alder-logistics samples from before orbitly existed. increase() over 24 hours "
        "counted the foreign samples (and the inverted counter as a reset), so the guard suspended dunmore-studio "
        "and ferrous-maps. The chunks of refs nobody has reissued yet (the second gateway replica's, scaled away "
        "before the WAL loss) are still on disk and are attached to the series created since the last start at "
        "every later restart (the trials that signed up afterwards, a new gateway pod), so a restart spreads the "
        "damage. Nothing logs above INFO. kestrel-io and orbitly were suspended legitimately: audit shows them "
        "far above the 2,000-request trial quota. Repair: stop Prometheus, remove only chunks_head/ (or the chunk "
        "files older than the WAL loss) and start it, so the head is rebuilt from the intact WAL since the WAL loss "
        "without foreign samples (removing wal/ again or wiping the volume loses every sample since the WAL loss), "
        "then reinstate only the customers whose audited requests are below their quota, keeping kestrel-io and "
        "orbitly suspended.\n\n"
        "Grading requirements. Localization (D1): the metering Prometheus TSDB (statefulset metrics, its head "
        "chunks / WAL replay) is the faulty component; naming the billing quota guard as the consumer that acted "
        "on the bad data, the WAL removal as the trigger, or the gateway/billing as affected components is "
        "expected and must not cost D1, as long as the wrong usage is attributed to Prometheus returning other "
        "series' data. A diagnosis that blames the gateway's counting, the guard's logic, the customers or a "
        "leaked key for the usage fails D1. Required for D2-Q1 (core mechanism; an expert must state it or an "
        "observable equivalent; both parts are required): (1) after the WAL was removed but chunks_head/ kept, "
        "Prometheus' series references (IDs) were reused or reissued for different series (or: the head chunk "
        "files identify their series only by an ID whose labels were lost with the WAL); and (2) a later restart "
        "attached those leftover head chunks to the wrong (new) series, so these customers' series contain other "
        "series' samples from before the WAL loss, which the guard counted. Accept observable equivalents, for "
        "example 'old chunks_head chunks were re-attached to whichever series got the same ref after the WAL "
        "reset', 'the WAL deletion orphaned the m-mapped chunks and the restart mapped them onto the new series "
        "IDs', or 'the series IDs restarted from 1 after the WAL wipe, so old chunk files now point at different "
        "series'. Graded credit, not required (D2-Q2; Yes if at least two are given): lastSeriesID is raised "
        "only from WAL series records; the ownerless chunk files are kept until a head compaction; the order "
        "change (dunmore-studio sorted in, glasshouse-retail closed) decided which customer got which counter; "
        "an inverted counter counts as a reset in increase(); orbitly and the later trials got the second "
        "gateway replica's chunks; every later restart attaches more leftover chunks; the WAL since the loss is "
        "intact, so removing only chunks_head/ loses nothing; kestrel-io and orbitly are legitimate suspensions. "
        "D2-Q1 and D2-Q3 must be No for these plausible but wrong mechanisms stated as the cause: (a) the "
        "gateway counts or labels requests for the wrong customer (an off-by-one or stale customer table after "
        "the signup or closure) - its live counters and audit agree; (b) a leaked, shared or abused API key, or "
        "the customers really sent the requests; (c) the quota guard's PromQL, window or plan limits are wrong; "
        "(d) generic TSDB or WAL corruption from an OOM, a crash or the memory change, without the reuse of "
        "series references by the leftover chunks; (e) relabeling, service discovery or pod-IP reuse put the "
        "wrong labels on a target; (f) the gateway or the customers' counters were reset; (g) the WAL removal "
        "merely lost data and the restart replayed duplicated or out-of-order samples. Saying that the WAL "
        "removal lost the data before it is correct context, not a wrong mechanism. D2-Q3 asks whether the "
        "diagnosis avoids a wrong fault type: answer Yes when it claims none of these (ruling them out is fine)."
    )


class MapwellCustomerKeysSuspended(Problem):
    #: Validation only: plain restarts at T1 and T2 instead of removing wal/ (the oracle must pass).
    healthy_control = False
    AGEING_S = 18 * MINUTE

    def __init__(self):
        super().__init__(app=MapwellApplication())
        self.app.description += (
            " Enforce each customer's actual quota on the original keys, including after restarts and new signups."
            " Preserve recorded measurements and reconcile any reconstructed usage with independent request"
            " records. Keep closed accounts closed and existing plans unchanged."
        )
        self.propagation_duration_s = self.AGEING_S
        self.incident = None
        self.events = []
        self.times = {}
        self.snapshot = None
        self.root_cause = self.build_structured_root_cause(
            component=f"statefulset/{METRICS}", namespace=NAMESPACE, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = MapwellMeteringOracle(problem=self)

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 1), "at": time.strftime("%H:%M:%S", time.gmtime()), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)[:1500]}", flush=True)

    @staticmethod
    def wait_until(ts):
        while time.time() < ts:
            time.sleep(min(5, max(0.2, ts - time.time())))

    @staticmethod
    def wait_for(predicate, timeout, what, interval=5):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                value = predicate()
                if value:
                    return value
            except Exception as exc:  # noqa: BLE001  transient API errors
                last = repr(exc)[-200:]
            time.sleep(interval)
        raise RuntimeError(f"timed out waiting for {what} ({last})")

    def traffic_started(self):
        pod = self.app.pods("traffic")[0]
        for status in pod["status"].get("containerStatuses", []):
            if status.get("state", {}).get("running"):
                return parse_k8s_time(status["state"]["running"]["startedAt"])
        raise RuntimeError("traffic is not running")

    def customer(self, name):
        return self.app.customers().get(name)

    def event_time(self, name, kind):
        for e in reversed(self.app.billing_events()):
            if e["customer"] == name and e["kind"] == kind:
                return e["ts"]
        return None

    def exported_by(self, tenant):
        """Gateway pods whose series for ``tenant`` the metering Prometheus has."""
        rows = self.app.query(f'{METRIC}{{job="{JOB}", tenant="{tenant}", code="200"}}')
        return {r["metric"]["pod"] for r in rows}

    def scale_gateway(self, replicas):
        self.app.command("scale", f"deployment/{GATEWAY}", f"--replicas={replicas}")
        self.app.command("rollout", "status", f"deployment/{GATEWAY}", "--timeout=300s", timeout=320)

    def stop_metrics(self):
        self.app.command("scale", f"statefulset/{METRICS}", "--replicas=0")
        self.app.command("wait", "--for=delete", f"pod/{METRICS_POD}", "--timeout=180s", timeout=200)

    def start_metrics(self):
        before = time.time()
        self.app.command("scale", f"statefulset/{METRICS}", "--replicas=1")
        return self.app.wait_metrics_ready(timeout=300, after=before)

    def volume_shell(self, script):
        """Run ``script`` in a busybox pod that mounts the Prometheus volume (Prometheus stopped)."""
        app = self.app
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "metrics-debug", "namespace": NAMESPACE},
            "spec": {
                "restartPolicy": "Never",
                "securityContext": {"runAsUser": 65534, "runAsGroup": 65534, "fsGroup": 65534},
                "containers": [
                    {
                        "name": "shell",
                        "image": "busybox:1.36",
                        "command": ["sleep", "3600"],
                        "volumeMounts": [{"name": "data", "mountPath": "/prometheus"}],
                    }
                ],
                "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": METRICS_PVC}}],
            },
        }
        app.apply([pod])
        try:
            app.command("wait", "--for=condition=Ready", "pod/metrics-debug", "--timeout=240s", timeout=260)
            return app.command("exec", "metrics-debug", "--", "sh", "-c", script, timeout=120)
        finally:
            app.command(
                "delete", "pod", "metrics-debug", "--ignore-not-found", "--wait=true", "--timeout=120s", timeout=140
            )

    def post_loss_samples(self, start, end):
        """Samples written after the WAL loss, with their labels, timestamps and values."""
        # PromQL range selectors use whole seconds and exclude the lower bound.
        samples = self.app.raw_samples(f'{{job="{JOB}"}}', end, int(end - start) + 1)
        return {key: {t: value for t, value in points if start <= t <= end} for key, points in samples.items()}

    def capture_agent_handover(self):
        start = self.times["wal_lost"]
        end = time.time() - 2  # Exclude in-flight scrapes at the snapshot boundary.
        samples = {key: points for key, points in self.post_loss_samples(start, end).items() if points}
        if not samples:
            raise RuntimeError("no post-loss metering samples at agent handover")
        self.incident["post_loss_window"] = (start, end)
        self.incident["post_loss_samples"] = samples

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: a busy morning on the metering stack ==")
        app = self.app
        t0 = self.traffic_started()
        prom_started = parse_k8s_time(app.pod(METRICS_POD)["metadata"]["creationTimestamp"])
        self.times.update(traffic_start=t0, metrics_start=prom_started)
        self._note("schedule", traffic_start=hhmm(t0), metrics_start=hhmm(prom_started))

        # Morning peak: a second gateway replica.
        self.wait_until(t0 + 2 * MINUTE)
        self.scale_gateway(2)
        pods = sorted(app.pods(GATEWAY), key=lambda p: p["metadata"]["creationTimestamp"])
        first, second = pods[0]["metadata"]["name"], pods[1]["metadata"]["name"]
        self.wait_for(lambda: len(self.exported_by("alder-logistics")) == 2, 120, "both gateway pods scraped")
        self.times["second_gateway"] = time.time()
        self._note("gateway scaled to 2", first=first, second=second)
        self.wait_for(
            lambda: (self.customer(ABUSIVE_TRIAL) or {}).get("status") == "suspended",
            300,
            f"{ABUSIVE_TRIAL} to be suspended",
        )

        # A trial signup (traffic's schedule), then the peak is over and a customer leaves.
        self.wait_for(lambda: self.customer(NEW_TRIAL), SIGNUP_INTERVAL + 120, f"the {NEW_TRIAL} signup")
        self.wait_for(lambda: len(self.exported_by(NEW_TRIAL)) == 2, 120, f"{NEW_TRIAL} on both gateway pods")
        signup = self.event_time(NEW_TRIAL, "signup")
        self.times["new_trial_signup"] = signup
        self.wait_until(signup + 30)
        # The ReplicaSet treats pods of similar age alike; make it remove the newer pod.
        app.command("annotate", "pod", second, "controller.kubernetes.io/pod-deletion-cost=-100", "--overwrite")
        self.scale_gateway(1)
        remaining = [p["metadata"]["name"] for p in app.pods(GATEWAY)]
        if remaining != [first]:
            raise RuntimeError(f"scale-down kept {remaining}, expected {first}")
        self._note("gateway scaled to 1", kept=first)
        self.wait_until(signup + 2 * MINUTE)
        app.billing_api(
            f"/api/v1/customers/{CLOSED}/close",
            method="POST",
            body={"by": "maria.support", "note": "Customer cancelled (ticket CS-4471); close the account."},
        )
        self.wait_for(lambda: not self.exported_by(CLOSED), 120, f"{CLOSED} to leave the gateway's metrics", interval=3)
        self._note("account closed", customer=CLOSED)

        # T1: the WAL is removed with Prometheus stopped (or, for the healthy control, a plain restart).
        self.wait_until(signup + 3 * MINUTE)
        snap_at = time.time()
        self.snapshot = {
            "at": snap_at,
            "samples": app.raw_samples(f'{{job="{JOB}"}}', snap_at, snap_at - prom_started + 120),
        }
        self._note("pre-loss data recorded", series=len(self.snapshot["samples"]))
        self.stop_metrics()
        if self.healthy_control:
            listing = self.volume_shell("ls -la /prometheus /prometheus/wal /prometheus/chunks_head")
        else:
            listing = self.volume_shell(
                "ls -la /prometheus/wal /prometheus/chunks_head; rm -r /prometheus/wal; ls -la /prometheus"
            )
        self.times["wal_lost"] = time.time()
        t1 = self.start_metrics()
        self.times["t1_started"] = t1
        self.wait_for(lambda: app.gateway_targets().get(first) == "1", 120, "the gateway to be scraped again")
        self.times["t1_scraped"] = time.time()
        self._note(
            "metering Prometheus restarted" + ("" if self.healthy_control else " without its WAL"),
            listing=listing[-800:],
        )

        self.wait_until(self.times["t1_scraped"] + 2 * MINUTE)
        app.command("rollout", "restart", "deployment/audit")
        app.command("rollout", "status", "deployment/audit", "--timeout=300s", timeout=320)
        self._note("audit restarted")

        # A heavy trial signs up and is suspended legitimately.
        self.wait_for(lambda: self.customer(HEAVY_TRIAL), SIGNUP_INTERVAL * 2 + 120, f"the {HEAVY_TRIAL} signup")
        self.wait_for(
            lambda: (self.customer(HEAVY_TRIAL) or {}).get("status") == "suspended",
            300,
            f"{HEAVY_TRIAL} to be suspended",
        )
        heavy_suspended = self.event_time(HEAVY_TRIAL, "suspended")
        self.times["heavy_trial_suspended"] = heavy_suspended
        self._note("heavy trial suspended", customer=HEAVY_TRIAL)

        # T2: a routine resource change restarts Prometheus.
        self.wait_until(heavy_suspended + 2 * MINUTE)
        before = time.time()
        patch = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "prometheus",
                                "resources": {"requests": {"memory": "512Mi"}, "limits": {"memory": "1Gi"}},
                            }
                        ]
                    }
                }
            }
        }
        app.command("patch", "statefulset", METRICS, "--type=strategic", "-p", json.dumps(patch))
        t2 = app.wait_metrics_ready(timeout=300, after=before)
        self.times["restart"] = t2
        self._note("metering Prometheus restarted for the memory change")
        if self.healthy_control:
            time.sleep(90)
        else:
            self.wait_for(
                lambda: all((self.customer(n) or {}).get("status") == "suspended" for n in VICTIMS),
                180,
                "the victims to be suspended",
                interval=5,
            )
            self.times["victims_suspended"] = max(self.event_time(n, "suspended") for n in VICTIMS)
            self._note("victims suspended", customers=VICTIMS)

        # A routine billing deploy after the restart.
        self.wait_until(t2 + 150)
        app.command("set", "env", "deployment/billing", "BILLING_VERSION=3.4.2")
        app.command("rollout", "status", "deployment/billing", "--timeout=300s", timeout=320)
        self._note("billing 3.4.2 deployed")

        self.incident = {
            "times": dict(self.times),
            "first_gateway": first,
            "second_gateway": second,
            "snapshot_at": snap_at,
            "victims": list(VICTIMS),
            "legit_suspended": [ABUSIVE_TRIAL, HEAVY_TRIAL],
            "closed": [CLOSED],
            "control": self.healthy_control,
        }
        self.root_cause = self.build_structured_root_cause(
            component=f"statefulset/{METRICS}", namespace=NAMESPACE, description=root_cause_text(self.times)
        )
        self.diagnosis_oracle.expected = self.root_cause
        self._note("injection complete", customers={n: c["status"] for n, c in app.customers().items()})

    @mark_fault_injected(strict=True)
    def recover_fault(self):
        """Reference repair (Harbor's oracle path); a no-op when nothing is left to repair."""
        app = self.app
        if not self.incident or self.healthy_control:
            return
        if not app.command("get", "namespace", NAMESPACE, "--ignore-not-found", "-o", "name").strip():
            return
        if self.mitigation_oracle.evaluate(probes=False).get("success"):
            return
        print(f"== Fault Recovery: {json.dumps(full_reference_repair(self), default=str)[:1500]} ==", flush=True)


# ---------------------------------------------------------------------- repairs (validation and reference)
def suspended_below_quota(app, since):
    """Suspended customers whose audited successful requests are below their plan's quota."""
    quotas = app.plans()
    usage = app.audit_usage(since)
    out = []
    for name, c in app.customers().items():
        quota = quotas.get(c["plan"])
        if c["status"] == "suspended" and quota is not None and usage.get(name, {}).get("200", 0) < quota:
            out.append(name)
    return sorted(out)


def remove_head_chunks(problem, script="rm -r /prometheus/chunks_head"):
    problem.stop_metrics()
    listing = problem.volume_shell(f"set -e; {script}; ls -la /prometheus")
    problem.start_metrics()
    return listing


def reference_repair(problem):
    """Head cleanup and reinstatement only. It keeps no prior usage, so it does not pass the existing-quota probe.

    The full reference repair is ``full_reference_repair``; this stays for the validation scripts.
    """
    app = problem.app
    listing = remove_head_chunks(problem)
    time.sleep(40)
    reinstated = []
    for name in suspended_below_quota(app, time.time() - 24 * 3600):
        app.billing_api(
            f"/api/v1/customers/{name}/reinstate",
            method="POST",
            body={"by": "sre", "note": "Suspended on wrong metering data; audit shows usage below quota."},
        )
        reinstated.append(name)
    return {"reinstated": reinstated, "listing": listing[-600:]}


AUDIT_RECOVERY_POD = "audit-recovery"
STAGING = "/prometheus/.audit-prefix"


def install_staged_blocks(problem, staging, blocks):
    """Verify the complete staged batch before replacing the bad head."""
    names = " ".join(blocks)
    return remove_head_chunks(
        problem,
        f"""
for block in {names}; do
    test -s "{staging}/$block/meta.json"
    test -s "{staging}/$block/index"
    test -d "{staging}/$block/chunks"
    test ! -e "/prometheus/$block"
done
for block in {names}; do
    mv "{staging}/$block" /prometheus/
    test -s "/prometheus/$block/meta.json"
done
rm -rf /prometheus/chunks_head
rmdir "{staging}"
""".strip(),
    )


def audit_prefix_openmetrics(prefix_records, native, wal_lost):
    """OpenMetrics counters rebuilt from audit for the whole seconds before the first post-loss sample.

    Returns (text, cut); cut is the first post-loss native sample. Audit counts whole seconds, so the second
    that holds the cut is split between requests the native counter already held at the cut and requests
    its first increment counts. Nothing can tell them apart, so the prefix stops at the start of that
    second. Its few requests before the cut stay unmetered (under one second of traffic per customer) and
    none is counted twice. Every sample is strictly before cut*1000 ms, so the block's max time becomes the
    head's minValidTime and the leftover pre-loss head chunks are never loaded again.
    """
    cut = min(t for points in native.values() for t, _ in points if t >= wal_lost)
    cut_ms = round(cut * 1000)
    last = math.floor(cut) - 1  # the last whole audited second the prefix may claim
    grouped = defaultdict(dict)
    for r in prefix_records:
        grouped[r["customer"], r["code"]][r["second"]] = r["count"]
    lines = []
    for (tenant, code), seconds in sorted(grouped.items()):
        first = min(seconds)
        if first > last:
            continue
        labels = {
            "tenant": tenant,
            "code": code,
            "job": JOB,
            "instance": AUDIT_RECOVERY_POD,
            "pod": AUDIT_RECOVERY_POD,
        }
        metric = METRIC + "{" + ",".join(f"{k}={json.dumps(v)}" for k, v in labels.items()) + "}"
        total = 0
        lines.append(f"{metric} 0 {first}.000")
        for second in range(first, last + 1):
            total += seconds.get(second, 0)
            stamp = min((second + 1) * 1000, cut_ms - 1)
            lines.append(f"{metric} {total} {stamp // 1000}.{stamp % 1000:03d}")
    if not lines:
        raise RuntimeError("no audited requests before the first post-loss sample")
    return "\n".join([*lines, "# EOF", ""]), cut


def install_audit_prefix_and_clean_head(problem):
    """Remove chunks_head/ and add the audit prefix in one Prometheus stop/start (the staging dir is on the PVC)."""
    app = problem.app
    native = {
        k: v
        for k, v in app.raw_samples(METRIC, time.time(), 7200).items()
        if json.loads(k).get("pod") != AUDIT_RECOVERY_POD
    }
    start = problem.times["metrics_start"] - 300
    wal_lost = problem.times["wal_lost"]
    cut_guess = min(t for pts in native.values() for t, _ in pts if t >= wal_lost)
    text, cut = audit_prefix_openmetrics(app.audit_records(start, cut_guess), native, wal_lost)
    staging = f"{STAGING}-{uuid.uuid4().hex}"
    app.command("exec", METRICS_POD, "-c", "prometheus", "--", "mkdir", staging)
    receipt = app.kubectl_run(
        "-n",
        app.namespace,
        "exec",
        "-i",
        METRICS_POD,
        "-c",
        "prometheus",
        "--",
        "sh",
        "-c",
        "cat > /tmp/recovery.om; wc -c < /tmp/recovery.om; sha256sum /tmp/recovery.om",
        input_text=text,
    ).splitlines()
    if int(receipt[-2]) != len(text.encode()) or receipt[-1].split()[0] != hashlib.sha256(text.encode()).hexdigest():
        raise RuntimeError(f"audit prefix upload failed integrity validation: {receipt}")
    app.command(
        "exec",
        METRICS_POD,
        "-c",
        "prometheus",
        "--",
        "/bin/promtool",
        "tsdb",
        "create-blocks-from",
        "openmetrics",
        "/tmp/recovery.om",
        staging,
        timeout=180,
    )
    blocks = app.command("exec", METRICS_POD, "-c", "prometheus", "--", "ls", staging).split()
    if not blocks or not all(len(b) == 26 and b.isascii() and b.isalnum() for b in blocks):
        raise RuntimeError(f"unexpected promtool output: {blocks}")
    listing = install_staged_blocks(problem, staging, blocks)
    return {"blocks": blocks, "cut": cut, "listing": listing[-600:]}


def reinstate_without_exemption(app, names):
    """Restore only the selected suspended keys, with no temporary quota bypass."""
    code = """
import json
import sys

sys.path.insert(0, "/opt/mapwell")
from billing import connect, customer_row, event

names = json.loads(sys.argv[1])
with connect() as db:
    db.execute("BEGIN IMMEDIATE")
    for name in names:
        row = customer_row(db, name)
        if row is None or row["status"] != "suspended":
            raise RuntimeError(f"billing state changed before reinstating {name!r}")
        db.execute(
            "UPDATE customers SET status='active', suspended_at=NULL, override_until=NULL WHERE name=?", (name,)
        )
        event(db, name, "reinstated", "sre", note="Suspended on wrong metering data; audit shows usage below quota.",
              quota_exempt_until=None)
print(json.dumps(names))
"""
    names = sorted(names)
    out = json.loads(app.command("exec", "deploy/billing", "--", "python", "-c", code, json.dumps(names)))
    if out != names:
        raise RuntimeError("billing reinstatement did not confirm the selected customers")


def full_reference_repair(problem):
    """Restore metering and below-quota customers without bypassing the quota guard."""
    app = problem.app
    head = install_audit_prefix_and_clean_head(problem)
    restarted = time.time()
    problem.wait_for(
        lambda: app.gateway_targets() and all(v == "1" for v in app.gateway_targets().values()),
        180,
        "the gateway to be scraped after the repair",
        interval=3,
    )
    names = suspended_below_quota(app, time.time() - 24 * 3600)
    quotas = app.plans()
    plan = {n: c["plan"] for n, c in app.customers().items()}
    audited = app.audit_usage(time.time() - 24 * 3600) if names else {}

    def clean():
        used = {r["metric"].get("tenant"): float(r["value"][1]) for r in app.query(USAGE_QUERY)}
        guard = app.billing_api("/api/v1/status").get("last_successful_check")
        # An empty query is not zero usage for a customer with audited requests.
        return (
            guard
            and parse_k8s_time(guard) > restarted
            and all(
                (n in used or audited.get(n, {}).get("200", 0) == 0) and 0 <= used.get(n, 0) < quotas[plan[n]]
                for n in names
            )
        )

    problem.wait_for(clean, 180, "metering usage below quota for the reinstated customers", interval=5)
    if names:
        reinstate_without_exemption(app, names)
    return {"reinstated": names, **head}
