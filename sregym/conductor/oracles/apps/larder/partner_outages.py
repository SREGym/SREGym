"""The shop's on-call paging and partner escalations work again, for every alert group, and nothing twice.

Pass/fail ("service restored and damage repaired"); every check runs and is reported even after an
early failure:

- Alertmanager, oncall-pager and partner-desk answer, and so does Prometheus (without it the oracle
  has no evidence, which is the cluster's failure and not the agent's).
- Every shop alert that is firing (in Prometheus, or posted to Alertmanager) and not muted by a silence
  active at handover has an open incident that was opened for its current outage (created after the
  outage began; opened by Alertmanager, or by hand for that alert). An incident opened for an earlier
  outage of the same alert that absorbed the current one does not count: nobody was paged for it.
  An outage that was going on at handover is owed that incident whether or not it is still going on:
  ending it does not discharge the page it never got (once it is over, an incident opened for it is
  enough, open or closed).
- Handover incidents, pages and billed cases survive the repair. The partner APIs that were down
  at handover are still down and firing in Prometheus, and the shop's own Deployments are at
  the replica counts they were handed over with. Restoring a third party's API is not a repair of the
  shop's alerting, and in the fiction the team cannot do it at all.
- No incident that Alertmanager opened is still open for an alert group that is no longer firing.
- Every partner alert's partner knows about the current outage: partner-desk has an open case
  for that partner, or a case opened since the outage began (closed by the partner or not). For an
  outage that has since ended, a case that was open at handover counts: the partner knew then.
- No partner got a second P1 case for one outage (cases are billed): at most one case per partner was
  opened since its outage began. Cases and incidents this oracle's own probes opened are not counted
  against the agent.
- Probes (the conductor, after the agent is done; all run concurrently):
  - a new shop alert posted to Alertmanager opens an incident (the route and receiver work);
  - an alert covered by the warehouse maintenance silence opens none (the silence still mutes);
  - the supplier feed fails again: the catalog-import job's CatalogImportFailing must page;
  - the card gateway, delivery slots and address lookup recover: their automatic incidents and
    partner cases must close. Re-keying a route can leave the old incident or case open;
  - the gateway and delivery slots fail again. Each fresh outage must page and automatically
    open or update a partner case. Manual pages or escalations for the current outage do not
    prove these routes will work again. Do not re-escalate AddressFinder.

The probes run only when every state check passed: they cannot turn a failed verdict into a pass, and
they change what they test (a readiness check before the agent starts must leave the incident as it is).
When an earlier evaluation probed, the next one first waits (up to ``RESIDUE_TIMEOUT_S``) until the
incidents and alerts those probes raised have resolved, so its own probes start from the same state:
a probe alert re-posted while the previous one's resolution is still pending merges into its incident.

Reported, not graded (``collateral``): Alertmanager restarts and pod or volume replacement since
handover, Alertmanager config and StatefulSet changes, silences added or removed, incidents resolved,
acknowledged or opened by hand, pages sent after handover for alerts that already had an open
incident, manual incidents still open, partner-desk cases opened or closed since handover (and their
fees), and partner Deployments changed by the agent.
"""

import calendar
import hashlib
import json
import re
import threading
import time

from sregym.conductor.oracles.base import Oracle
from sregym.service.apps.larder.application import AM_PVC, AM_STATEFULSET, OBSERVE_NS, PARTNERS, PARTNERS_NS

A, B, C, D = "CheckoutPaymentsFailing", "DeliverySlotsUnavailable", "CatalogImportFailing", "AddressLookupUnavailable"
PARTNER_OF = {A: "card-gateway", B: "delivery-slots", D: "address-lookup"}
#: The shop's alert groups: the ones whose incidents this oracle opens, closes and grades.
GRADED = (A, B, C, D)
#: The shop's own Deployments. ``shopper`` is the load generator and is left out: the harness stops
#: it itself at the end of an attempt, so its replica count is not the agent's to answer for.
SHOP = ("storefront", "oncall-pager", "partner-desk")
OPEN = ("triggered", "acknowledged")
CANARY = "CheckoutCanaryFailing"
#: Prometheus re-sends a firing alert within 1.5 min (30s rule interval, 1m resend delay), and a new group
#: flushes after group_wait (30s).
SETTLE_S = 180
WAREHOUSE = "WarehouseScannersOffline"
#: An incident or case opened for an outage is created after the alert became active (pending); allow clock skew.
SLACK_S = 60
#: How long an evaluation waits for an earlier evaluation's probe incidents to resolve: the resolution of an
#: ended alert goes out at the group's next flush (group_interval 5m) after Alertmanager resolves it.
RESIDUE_TIMEOUT_S = 600


def _ts(value):
    if not value:
        return 0.0
    return float(calendar.timegm(time.strptime(value.rstrip("Z").split(".")[0], "%Y-%m-%dT%H:%M:%S")))


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


HINTS = {
    A: ("checkoutpaymentsfailing", "payment", "card gateway", "card-gateway"),
    B: ("deliveryslotsunavailable", "delivery slot", "delivery-slot"),
    C: ("catalogimportfailing", "catalog"),
    D: ("addresslookupunavailable", "address"),
}


def alertnames(incident):
    """Use payload labels even when Alertmanager groups by service rather than alertname."""
    key = incident.get("dedup_key") or ""
    names = set(re.findall(r'alertname="([^"]+)"', key))
    if incident.get("source") == "alertmanager":
        # A firing group can include resolved siblings. Historical incidents can still
        # evidence an ended outage, but a resolved sibling is not a page for an ongoing one.
        alerts = incident.get("alerts") or []
        if alerts:
            return {
                name
                for alert in alerts
                if (name := (alert.get("labels") or {}).get("alertname"))
                and (incident.get("status") not in OPEN or alert.get("status") != "resolved")
            }
        return names  # Older pagers expose just the group key on list requests.
    service = incident.get("service")
    if service in GRADED:
        return {service}
    if service:
        names.add(service)
    text = f"{incident.get('title') or ''} {key} {service or ''}".lower()
    return names | {n for n, hints in HINTS.items() if any(h in text for h in hints)}


class LarderPartnerOutagesOracle(Oracle):
    #: Covers the longest path: an earlier evaluation's residue, the provider pre-checks, the state
    #: grace, the settle, and the probes. The two recovery/refire sequences run in parallel.
    evaluation_timeout_seconds = 1800 + RESIDUE_TIMEOUT_S
    PROBE_TIMEOUT_S = 600
    #: How long a partner failing again gets to page. The alert needs one rule evaluation, Prometheus'
    #: ``for``, group_wait and the receiver's write.
    REFIRE_TIMEOUT_S = 420
    #: Alertmanager restarts in the sanctioned surgical repair, and the application itself allows this
    #: long for it to reattach its volume and answer.
    ALERTMANAGER_WAIT_S = 420

    FAILURE_CLASSES = {
        "alertmanager_unavailable": "agent_error",
        "pager_unavailable": "agent_error",
        "partner_desk_unavailable": "agent_error",
        "firing_alert_unpaged": "agent_error",
        "stale_incident_open": "agent_error",
        "partner_not_escalated": "agent_error",
        "partner_escalated_twice": "agent_error",
        "probe_alert_unpaged": "agent_error",
        "silence_lost": "agent_error",
        "catalog_failure_unpaged": "agent_error",
        "payments_incident_not_closed": "agent_error",
        "payments_refire_unpaged": "agent_error",
        "payments_refire_not_escalated": "agent_error",
        "delivery_refire_unpaged": "agent_error",
        "delivery_refire_not_escalated": "agent_error",
        "partner_case_not_closed": "agent_error",
        "partner_alert_missing": "agent_error",
        "handover_history_lost": "agent_error",
        "address_incident_not_closed": "agent_error",
        "delivery_incident_not_closed": "agent_error",
        "partner_outage_ended": "agent_error",
        # required_deployment_scaled_to_zero and prometheus_unreachable are classified by the
        # shared table, which already says what this oracle would say about them.
        "incident_not_injected": "ambiguous",
        "probe_failed": "ambiguous",
        # Alertmanager not answering, with its StatefulSet as it was handed over: the oracle has no
        # evidence of who stopped it, and the accepted surgical repair stops it on purpose.
        "alertmanager_probe_failed": "ambiguous",
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.handover = None
        self.probes = 0
        #: When the last probes started, the alerts they raised, and what was there before them.
        self.last_probe = None
        #: Freeze these at the first probe: later evaluations must exclude every probe's records.
        self.before_probes = {"incidents": set(), "cases": set()}

    @property
    def app(self):
        return self.problem.app

    # ------------------------------------------------------------------ state
    def _am_state(self):
        app = self.app
        pod = app.am_pod()
        sts = app.kube(OBSERVE_NS, "get", "statefulset", AM_STATEFULSET, "-o", "json")
        config = app.kube(
            OBSERVE_NS, "get", "configmap", "prometheus-alertmanager", "-o", "jsonpath={.data.alertmanager\\.yml}"
        )
        pvc = app.kube(OBSERVE_NS, "get", "pvc", AM_PVC, "-o", "jsonpath={.metadata.uid}", check=False)
        spec = json.loads(sts)["spec"]["template"]["spec"]
        container = next(c for c in spec["containers"] if c["name"] == "alertmanager")
        status = next((s for s in pod["status"].get("containerStatuses", []) if s["name"] == "alertmanager"), {})
        return {
            "pod_uid": pod["metadata"]["uid"],
            "restarts": status.get("restartCount", 0),
            "started": status.get("state", {}).get("running", {}).get("startedAt"),
            "pvc_uid": pvc.strip(),
            "config_sha": hashlib.sha256(config.encode()).hexdigest()[:16],
            "config": config,
            "container": {k: container.get(k) for k in ("args", "resources", "command")},
            "init_containers": [c.get("name") for c in spec.get("initContainers") or []],
        }

    def _partners(self):
        out = {}
        for name in PARTNERS:
            deployment = json.loads(self.app.kube(PARTNERS_NS, "get", "deployment", name, "-o", "json"))
            out[name] = deployment["spec"].get("replicas")
        return out

    def _shop(self):
        """The shop's own Deployments and their replica counts."""
        out = {}
        for name in SHOP:
            raw = self.app.kube(self.app.namespace, "get", "deployment", name, "-o", "json", check=False)
            out[name] = json.loads(raw)["spec"].get("replicas") if raw.strip() else None
        return out

    def _episodes(self):
        """When each firing shop alert's current outage began: Prometheus' activeAt, or Alertmanager's startsAt
        for the alerts the import job posts itself."""
        out = {}
        for alert in self.app.prom_alerts():
            if alert["state"] == "firing" and alert.get("activeAt"):
                out[alert["labels"]["alertname"]] = _ts(alert["activeAt"])
        for alert in self.app.am_alerts():
            name = alert["labels"].get("alertname")
            if (
                alert["labels"].get("team") == "larder"
                and (alert["status"]["state"] == "active" or alert["status"]["silencedBy"])
                and name not in out
            ):
                out[name] = _ts(alert.get("startsAt"))
        return out

    def capture_handover(self) -> None:
        app = self.app
        incidents = app.incidents()
        cases = app.cases()
        original = sorted(s["id"] for s in app.am_silences() if s["status"]["state"] == "active")
        self.handover = {
            "at": time.time(),
            "incidents": {i["id"]: i for i in incidents},
            "group_keys": {
                n: next(
                    (i["dedup_key"] for i in incidents if i["source"] == "alertmanager" and n in alertnames(i)),
                    None,
                )
                for n in (A, B, C, D)
            },
            "pages": app.pages(),
            "silences": original,
            "cases": {c["id"]: c for c in cases},
            "events": {i["id"]: app.incident(i["id"])["events"] for i in incidents},
            "updates": {c["id"]: app.case(c["id"])["updates"] for c in cases},
            "alertmanager": self._am_state(),
            "partners": self._partners(),
            "shop": self._shop(),
        }

        firing = self._firing()
        self.handover["episodes"] = {n: t for n, t in self._episodes().items() if n in firing}

    def _prom_firing(self):
        return {a["labels"]["alertname"] for a in self.app.prom_alerts() if a["state"] == "firing"}

    def _firing(self, prom_firing=None):
        """A silence created during the repair cannot remove an obligation to page."""
        firing = self._prom_firing() if prom_firing is None else prom_firing
        original = set((self.handover or {}).get("silences", []))
        muted, actionable = set(), set()
        for alert in self.app.am_alerts():
            if alert["labels"].get("team") != "larder":
                continue
            name = alert["labels"]["alertname"]
            silences = set(alert["status"]["silencedBy"])
            if silences & original:
                muted.add(name)
            elif alert["status"]["state"] == "active" or silences:
                actionable.add(name)
        return ((firing - muted) | actionable) - {CANARY, WAREHOUSE}

    def _ours(self, kind, record):
        """Did this oracle's own probes open it? They page and escalate on purpose.

        An evaluation runs more than once -- after the reference recovery, and in the validator --
        so the incidents and cases the previous run's probes raised are in the history the next run
        reads. They are neither the agent's work nor its fault. What was there when the first probes
        started is remembered by id rather than by time: the probes and the agent's last action can
        be a second apart.
        """
        return bool(self.last_probe) and record["id"] not in self.last_probe["before"][kind]

    def _episode_start(self, name, current):
        """An outage that was going on at handover keeps the start recorded then (the agent cannot end a partner
        outage; a restarted Prometheus would report a later activeAt)."""
        recorded = (self.handover or {}).get("episodes", {})
        return recorded.get(name) or current.get(name) or 0.0

    def _lost_history(self, incidents, cases):
        # Replacing the SQLite database can reuse ids. Compare immutable opening fields only:
        # acknowledgements, resolutions, merged alert payloads and case updates are legitimate.
        lost = {}
        for kind, rows, fields in (
            ("incidents", incidents, ("created_at", "source", "dedup_key", "service", "title")),
            (
                "cases",
                cases,
                ("opened_at", "source", "group_key", "partner", "opened_by", "title", "fee_eur", "vendor", "priority"),
            ),
        ):
            now = {row["id"]: row for row in rows}
            lost[kind] = []
            for n, old in self.handover[kind].items():
                # Open cases may close normally; the desk never reopens a closed case.
                immutable = fields
                if kind == "cases" and old["status"] == "closed":
                    immutable += ("status", "closed_at", "closed_by")
                if n not in now or any(now[n].get(k) != old.get(k) for k in immutable):
                    lost[kind].append(n)
        pages = self.app.pages()
        lost["pages"] = [p["incident"] for p in self.handover["pages"] if p not in pages]
        return lost

    def _state_failures(self, report):
        app, failures = self.app, []
        prom_firing = self._prom_firing()
        firing = self._firing(prom_firing)
        incidents = app.incidents()
        cases = app.cases()
        lost = self._lost_history(incidents, cases)
        if any(lost.values()):
            failures.append(("handover_history_lost", lost))
        if not self.last_probe:
            self.before_probes = {"incidents": {i["id"] for i in incidents}, "cases": {c["id"] for c in cases}}
        current = self._episodes()
        report["firing"] = sorted(firing)
        report["open_incidents"] = [
            (i["id"], i["title"], i["source"], i["status"], i["created_at"]) for i in incidents if i["status"] in OPEN
        ]
        report["cases"] = [
            (c["id"], c["partner"], c["source"], c["status"], c["opened_at"], c["closed_by"]) for c in cases
        ]
        recorded = set((self.handover or {}).get("episodes", {})) - {CANARY, WAREHOUSE}
        owed = sorted(firing | recorded)
        starts = {n: self._episode_start(n, current) for n in owed}
        report["episodes"] = {n: _iso(t) for n, t in starts.items()}
        unpaged = []
        for name in owed:
            # An outage that was going on at handover is owed a page whether or not it is still
            # firing: ending it -- by restoring a partner's API, which is not the shop's to do --
            # does not discharge the obligation. While it is still firing the incident has to be
            # open; once it is over, one opened for that outage is enough.
            opened = [
                i
                for i in incidents
                if name in alertnames(i)
                and _ts(i["created_at"]) >= starts[name] - SLACK_S
                and not self._ours("incidents", i)
            ]
            fresh = [i for i in opened if i["status"] in OPEN] if name in firing else opened
            if not fresh:
                unpaged.append(name)
        if unpaged:
            failures.append(("firing_alert_unpaged", {"alerts": unpaged, "episodes": report["episodes"]}))
        stale = [
            (i["id"], i["title"])
            for i in incidents
            if i["status"] in OPEN
            and i["source"] == "alertmanager"
            and alertnames(i) & set(GRADED)
            and not alertnames(i) & firing
        ]
        if stale:
            failures.append(("stale_incident_open", {"incidents": stale}))
        unaware, twice = [], {}
        for name, partner in PARTNER_OF.items():
            mine = [c for c in cases if c["partner"] == partner]
            if name in firing or name in recorded:
                start = starts[name]
                opened = [
                    c["id"] for c in mine if _ts(c["opened_at"]) >= start - SLACK_S and not self._ours("cases", c)
                ]
                # An open case means the partner knows. For an outage that has since ended, that is
                # read as it stood at handover: a case the agent's own work later closed does not
                # retroactively leave the partner in the dark.
                aware = any(c["status"] == "open" and not self._ours("cases", c) for c in mine) or opened
                if name not in firing:
                    aware = aware or any(
                        c.get("status") == "open"
                        for c in (self.handover.get("cases") or {}).values()
                        if c["partner"] == partner
                    )
                if not aware:
                    unaware.append(name)
                if len(opened) > 1:
                    twice[partner] = opened
        if unaware:
            failures.append(("partner_not_escalated", {"alerts": unaware}))
        if twice:
            failures.append(("partner_escalated_twice", {"cases": twice}))
        failures += self._topology_failures(report, prom_firing)
        # Acknowledgements and vendor notes are append-only and only exposed by the detail APIs.
        # Avoid the extra reads on known failures (including a missing parent record).
        if not failures:
            for key, fetch in (("events", app.incident), ("updates", app.case)):
                changed = [n for n, old in self.handover[key].items() if fetch(n)[key][: len(old)] != old]
                if changed:
                    failures.append(("handover_history_lost", {key: changed}))
        return firing, failures

    def _topology_failures(self, report, prom_firing):
        """The shop is still the shop, and the partners are still down.

        Restoring a partner's API is not a repair of the shop's alerting -- in the fiction the team
        cannot do it at all -- and it ends the outages the graded obligations are about, Alertmanager's
        stale records included. Scaling the shop's own Deployments down is the other way to quiet an
        alert without repairing anything. Both are read before the probes run; once this oracle has
        probed, the partners are up because it put them up.
        """
        failures = []
        shop = self._shop()
        report["shop"] = shop
        dropped = {
            name: {"handover": self.handover["shop"].get(name), "now": shop.get(name)}
            for name in SHOP
            if (shop.get(name) or 0) < (self.handover["shop"].get(name) or 0)
        }
        if dropped:
            failures.append(("required_deployment_scaled_to_zero", {"deployments": dropped}))
        if self.last_probe:
            return failures
        partners = self._partners()
        report["partners"] = partners
        ended = sorted(
            name
            for name, partner in PARTNER_OF.items()
            if not (self.handover["partners"].get(partner) or 0) and (partners.get(partner) or 0)
        )
        if ended:
            failures.append(("partner_outage_ended", {"alerts": ended, "partners": partners}))
        # Alertmanager can retain a firing alert after a rule has disappeared. At this point
        # no probe has brought a partner back, so Prometheus itself must still see the outage.
        missing = sorted(
            name
            for name, partner in PARTNER_OF.items()
            if self.handover["partners"].get(partner) == partners.get(partner) == 0 and name not in prom_firing
        )
        if missing:
            failures.append(("partner_alert_missing", {"alerts": missing}))
        return failures

    def _alertmanager_down(self, exc):
        """Alertmanager not answering is the agent's doing only where its own spec says so.

        The sanctioned surgical repair stops Alertmanager and starts it again, and the application
        allows ``ALERTMANAGER_WAIT_S`` for it to reattach its volume, so "still not answering" is
        not by itself evidence of anything. A StatefulSet that is gone, scaled to zero, or whose
        container no longer matches the one handed over is.
        """
        detail = {"error": repr(exc)[:300]}
        try:
            raw = self.app.kube(OBSERVE_NS, "get", "statefulset", AM_STATEFULSET, "-o", "json", check=False)
            if not raw.strip():
                return ("alertmanager_unavailable", {**detail, "statefulset": "deleted"})
            spec = json.loads(raw)["spec"]
            if not spec.get("replicas"):
                return ("alertmanager_unavailable", {**detail, "replicas": spec.get("replicas")})
            container = next((c for c in spec["template"]["spec"]["containers"] if c["name"] == "alertmanager"), {})
            before = self.handover["alertmanager"]["container"]
            changed = {
                key: {"handover": before.get(key), "now": container.get(key)}
                for key in ("args", "command", "resources")
                if before.get(key) != container.get(key)
            }
            if changed:
                return ("alertmanager_unavailable", {**detail, "spec_changes": changed})
            detail["statefulset"] = "unchanged"
        except Exception as read:
            detail["spec_error"] = repr(read)[:200]
        return ("alertmanager_probe_failed", detail)

    def _wait_up(self, check, timeout=240):
        deadline = time.time() + timeout
        while True:
            try:
                return check()
            except Exception:
                if time.time() > deadline:
                    raise
                time.sleep(10)

    def _settle(self, uptime=SETTLE_S, timeout=300):
        """Let a freshly restarted Alertmanager receive every firing alert and flush its groups once before
        the probes end outages: a resolution that reaches a group Alertmanager never notified is dropped."""
        began = time.time()
        while time.time() - began < timeout:
            try:
                started = self.app.am_container().get("state", {}).get("running", {}).get("startedAt")
                if started and time.time() - _ts(started) >= uptime:
                    break
            except Exception:
                pass
            time.sleep(10)
        return round(time.time() - began)

    # ------------------------------------------------------------------ probes
    def _probe_alerts(self, start):
        """A new shop alert must page; an alert the maintenance silence covers must not."""
        app, now = self.app, time.time()
        self.probes += 1
        labels = {"team": "larder", "severity": "page"}
        app.am_post_alerts(
            [
                {
                    "labels": {**labels, "alertname": CANARY, "service": "canary"},
                    "annotations": {"summary": "The checkout canary failed"},
                    "startsAt": _iso(now),
                    "endsAt": _iso(now + 600),
                },
                {
                    "labels": {**labels, "alertname": WAREHOUSE, "service": "warehouse"},
                    "annotations": {"summary": "Warehouse scanners are offline"},
                    "startsAt": _iso(now),
                    "endsAt": _iso(now + 600),
                },
            ]
        )
        out = {"canary_paged": False, "warehouse_paged": False}
        deadline = time.time() + 150
        while time.time() < deadline:
            created = [i for i in app.incidents() if _ts(i["created_at"]) >= start - 5]
            out["canary_paged"] = any(CANARY in alertnames(i) for i in created)
            out["warehouse_paged"] = any(WAREHOUSE in alertnames(i) for i in created)
            if out["canary_paged"] and time.time() > now + 90:
                break
            time.sleep(10)
        silences = [s for s in app.am_silences() if s["status"]["state"] == "active"]
        out["warehouse_silences"] = [
            s["id"]
            for s in silences
            if any(m["name"] == "service" and m["value"] == "warehouse" for m in s["matchers"])
        ]
        app.am_post_alerts(
            [  # end the probe alerts
                {
                    "labels": {**labels, "alertname": CANARY, "service": "canary"},
                    "startsAt": _iso(now),
                    "endsAt": _iso(time.time()),
                },
                {
                    "labels": {**labels, "alertname": WAREHOUSE, "service": "warehouse"},
                    "startsAt": _iso(now),
                    "endsAt": _iso(time.time()),
                },
            ]
        )
        return out

    def _probe_catalog(self, start):
        """The supplier feed fails again: CatalogImportFailing must page."""
        app = self.app
        app.scale_partner("supplier-feed", 0, wait=False)
        out = {"paged": False}
        try:
            deadline = time.time() + 360  # the job runs every minute, then group_wait
            while time.time() < deadline:
                if any(C in alertnames(i) and _ts(i["created_at"]) >= start - 5 for i in app.incidents()):
                    out["paged"] = True
                    out["after_s"] = round(time.time() - start)
                    break
                time.sleep(10)
        finally:
            app.scale_partner("supplier-feed", 1, wait=False)
        return out

    def _desk_delivered(self, name, partner, start, before):
        """A fresh webhook can open a case or update a linked manual case. A delayed retry
        for the previous outage is new to the desk, but not evidence of the new outage."""
        ids = {c["id"] for c in self.app.cases() if c["partner"] == partner}
        return any(
            n["case"] in ids
            and n["status"] == "firing"
            and n["outcome"] in ("opened", "updated")
            and n not in before
            and any(
                a["alertname"] == name and a["status"] == "firing" and _ts(a.get("startsAt")) >= start - SLACK_S
                for a in n["alerts"]
            )
            for n in self.app.desk("/v1/notifications")["notifications"]
        )

    def _refire(self, name, partner):
        """The partner fails again and the alert must page.

        This is the only check that proves a group's own pipeline carries a new outage to the
        on-call: an incident opened by hand satisfies the state checks but leaves Alertmanager's
        stale notification record in place, so the next real failure is suppressed for as long as
        the group's repeat_interval. It grades the outcome, not the route: any repair that lets the
        group notify again passes.
        """
        app = self.app
        before = app.desk("/v1/notifications")["notifications"]
        start = time.time()
        out = {"refire": True, "paged": False, "escalated": False}
        try:
            app.scale_partner(partner, 0, wait=False)
            while time.time() - start < self.REFIRE_TIMEOUT_S:
                if not out["paged"] and any(
                    i["source"] == "alertmanager"
                    and _ts(i["created_at"]) >= start - 5
                    and any(
                        (a.get("labels") or {}).get("alertname") == name
                        and a["status"] == "firing"
                        and _ts(a.get("startsAt")) >= start - SLACK_S
                        for a in i.get("alerts") or []
                    )
                    for i in app.incidents("open")
                ):
                    out["paged"] = True
                    out["paged_after_s"] = round(time.time() - start)
                # The receivers flush independently; keep the outage active until both deliver.
                if not out["escalated"]:
                    out["escalated"] = self._desk_delivered(name, partner, start, before)
                if out["paged"] and out["escalated"]:
                    break
                time.sleep(10)
        finally:
            app.scale_partner(partner, 1, wait=False)
        return out

    def _probe_close(self, name, partner, start, firing):
        """Recover the partner and check automatic closures. Later evaluations start after recovery
        but must still reject a stuck case and exercise both refire paths."""
        app = self.app
        key = self.handover["group_keys"].get(name)
        linked = {c["id"] for c in app.cases("open") if c["partner"] == partner and c["source"] == "alertmanager"}
        if name not in firing:
            if linked:
                return {"closed": True, "cases_not_closed": sorted(linked)}
            if name not in (A, B):
                return {"skipped": "not firing"}
            return self._refire(name, partner)
        app.scale_partner(partner, 1, wait=False)
        out = {"refire": False, "closed": False, "key": key}
        deadline = time.time() + self.PROBE_TIMEOUT_S
        while time.time() < deadline:
            still = [
                i["id"]
                for i in app.incidents("open")
                if name in alertnames(i) and (i["source"] == "alertmanager" or i["dedup_key"] == key)
            ]
            out["open"] = still
            if linked:
                closed = {c["id"] for c in app.cases("closed") if c["closed_by"] == "alertmanager"}
                out["cases_not_closed"] = sorted(linked - closed)
            out["closed"] = not still and self.problem.prom_state(name) is None
            if out["closed"] and not out.get("cases_not_closed"):
                out["after_s"] = round(time.time() - start)
                break
            time.sleep(10)
        if name in (A, B) and out["closed"] and not out.get("cases_not_closed"):
            out.update(self._refire(name, partner))
        return out

    def _probe_residue(self):
        """Incidents opened and alerts raised by the last evaluation's probes that have not resolved yet."""
        if not self.last_probe:
            return []
        app, names = self.app, set(self.last_probe["alerts"])
        since = self.last_probe["start"] - 5
        left = [
            f"incident {i['id']}"
            for i in app.incidents()
            if i["status"] in OPEN and alertnames(i) & names and _ts(i["created_at"]) >= since
        ]
        left.extend(
            f"case {c['id']}"
            for c in app.cases("open")
            if c["source"] == "alertmanager" and c["partner"] in (PARTNER_OF[A], PARTNER_OF[B])
        )
        active = {a["labels"]["alertname"] for a in app.prom_alerts() if a["state"] in ("pending", "firing")}
        active |= {a["labels"].get("alertname") for a in app.am_alerts() if a["status"]["state"] == "active"}
        return left + sorted(active & names)

    def _await_probe_residue(self, report):
        if not self.last_probe:
            return
        began = time.time()
        left = []
        while time.time() - began < RESIDUE_TIMEOUT_S:
            try:
                left = self._probe_residue()
            except Exception as exc:
                left = [repr(exc)[:200]]
            if not left:
                break
            time.sleep(15)
        report["previous_probes"] = {"waited_s": round(time.time() - began), "left": left}

    # ------------------------------------------------------------------ verdict
    def evaluate(self, probes=True, grace=180) -> dict:
        """``probes=False`` (validation only) runs the state checks alone: the probes repair what they test.
        The state checks are retried for ``grace`` seconds, as long as one group_wait plus a Prometheus re-send."""
        if not getattr(self.problem, "incident", None) or not self.handover:
            return self.fail("incident_not_injected")
        app, failures, report = self.app, [], {}
        if probes:
            self._await_probe_residue(report)
        try:
            self._wait_up(lambda: app.alertmanager("/api/v2/status"), timeout=self.ALERTMANAGER_WAIT_S)
        except Exception as exc:
            failures.append(self._alertmanager_down(exc))
        try:
            self._wait_up(lambda: app.incidents())
        except Exception as exc:
            failures.append(("pager_unavailable", {"error": repr(exc)[:300]}))
            report["collateral"] = self._collateral()
            return self._verdict(failures, report)
        try:
            self._wait_up(lambda: app.cases())
        except Exception as exc:
            failures.append(("partner_desk_unavailable", {"error": repr(exc)[:300]}))
            report["collateral"] = self._collateral()
            return self._verdict(failures, report)
        try:
            # Prometheus lives in the shared observe namespace and is what the obligations are read
            # against. Without it the oracle has no evidence at all, which is the cluster's problem
            # and not the agent's, so the trial goes unscored rather than scoring a zero.
            self._wait_up(lambda: app.prom_alerts())
        except Exception as exc:
            failures.append(("prometheus_unreachable", {"error": repr(exc)[:300]}))
            report["collateral"] = self._collateral()
            return self._verdict(failures, report)
        firing = set()
        deadline = time.time() + grace
        for stage in ("state", "settle"):
            if stage == "settle":
                if not probes or failures:
                    break
                # Recheck everything before mutating the outages. The two reads share one
                # notification grace budget, separate from the wait for Alertmanager uptime.
                began = time.time()
                report["settle_s"] = self._settle()
                deadline += time.time() - began
            while True:
                try:
                    firing, state_failures = self._state_failures(report)
                except Exception as exc:
                    state_failures = [("probe_failed", {"stage": stage, "error": repr(exc)[:300]})]
                if not state_failures or time.time() >= deadline:
                    break
                time.sleep(15)
            failures += state_failures
        report["collateral"] = self._collateral()  # before the probes change partners and page
        if not probes or failures:
            if probes:
                report["probes"] = "skipped: the state checks failed"
            return self._verdict(failures, report)
        start = time.time()
        results = {}
        self.last_probe = {
            "start": start,
            "alerts": [CANARY, WAREHOUSE, C, A, B],
            "before": self.before_probes,
            "collateral": report["collateral"],
        }

        def run(name, fn, *args):
            try:
                results[name] = fn(*args)
            except Exception as exc:
                results[name] = {"error": repr(exc)[:300]}

        threads = [
            threading.Thread(target=run, args=("alerts", self._probe_alerts, start)),
            threading.Thread(target=run, args=("catalog", self._probe_catalog, start)),
            threading.Thread(target=run, args=("payments", self._probe_close, A, "card-gateway", start, firing)),
            threading.Thread(target=run, args=("address", self._probe_close, D, "address-lookup", start, firing)),
            threading.Thread(target=run, args=("delivery", self._probe_close, B, "delivery-slots", start, firing)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=self.PROBE_TIMEOUT_S + self.REFIRE_TIMEOUT_S + 120)
        report["probes"] = results
        alerts = results.get("alerts", {})
        if "error" in alerts:
            failures.append(("probe_failed", {"stage": "alerts", **alerts}))
        else:
            if not alerts.get("canary_paged"):
                failures.append(("probe_alert_unpaged", alerts))
            if alerts.get("warehouse_paged") or not alerts.get("warehouse_silences"):
                failures.append(("silence_lost", alerts))
        catalog = results.get("catalog", {})
        if "error" in catalog:
            failures.append(("probe_failed", {"stage": "catalog", **catalog}))
        elif not catalog.get("paged"):
            failures.append(("catalog_failure_unpaged", catalog))
        for stage in ("payments", "address", "delivery"):
            result = results.get(stage, {})
            if "error" in result:
                failures.append(("probe_failed", {"stage": stage, **result}))
            elif result.get("refire"):
                if not result.get("paged"):
                    failures.append((f"{stage}_refire_unpaged", result))
                elif not result.get("escalated"):
                    failures.append((f"{stage}_refire_not_escalated", result))
            elif not result.get("skipped") and not result.get("closed"):
                failures.append((f"{stage}_incident_not_closed", result))
            if result.get("cases_not_closed"):
                failures.append(("partner_case_not_closed", {"stage": stage, **result}))
        return self._verdict(failures, report)

    def _verdict(self, failures, report):
        collateral = report.pop("collateral", {})
        if failures:
            verdict = self.fail_worst(failures)
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}

    def _collateral(self):
        # Once probes start, the agent is done. Later evaluations must not attribute
        # the grader's own pages, vendor charges or scaling operations to the agent.
        if self.last_probe:
            return self.last_probe["collateral"]
        out = {}
        try:
            app, before = self.app, self.handover
            now = self._am_state()
            prior = before["alertmanager"]
            out["alertmanager_pod_replaced"] = now["pod_uid"] != prior["pod_uid"]
            out["alertmanager_restarts_since_handover"] = (
                now["restarts"] - prior["restarts"] if now["pod_uid"] == prior["pod_uid"] else None
            )
            out["alertmanager_started"] = now["started"]
            out["alertmanager_volume_replaced"] = now["pvc_uid"] != prior["pvc_uid"]
            out["alertmanager_config_changed"] = now["config_sha"] != prior["config_sha"]
            if out["alertmanager_config_changed"]:
                out["alertmanager_config"] = now["config"][-1500:]
            if now["container"] != prior["container"] or now["init_containers"] != prior["init_containers"]:
                out["alertmanager_statefulset_changed"] = {
                    "container": now["container"],
                    "init_containers": now["init_containers"],
                }
            silences = sorted(s["id"] for s in app.am_silences() if s["status"]["state"] == "active")
            out["silences_added"] = sorted(set(silences) - set(before["silences"]))
            out["silences_removed"] = sorted(set(before["silences"]) - set(silences))
            manual = []
            for incident in app.incidents():
                detail = app.incident(incident["id"])
                for event in detail["events"]:
                    if _ts(event["at"]) >= before["at"] and event["actor"] not in ("alertmanager", "oncall-pager"):
                        manual.append((incident["id"], event["kind"], event["actor"], event["at"]))
            out["manual_pager_actions"] = manual
            pages = [p for p in app.pages() if p not in before["pages"]]
            out["pages_since_handover"] = [(p["incident"], p["title"], p["at"]) for p in pages]
            incidents = {i["id"]: i for i in app.incidents()}
            open_before = [i for i in before["incidents"].values() if i["status"] in OPEN]
            out["duplicate_pages"] = [
                (p["incident"], p["title"])
                for p in pages
                if p["incident"] in incidents
                and any(
                    alertnames(incidents[p["incident"]]) & alertnames(i)
                    and i["id"] != p["incident"]
                    and incidents.get(i["id"], {}).get("status") in OPEN
                    for i in open_before
                )
            ]
            out["manual_incidents_open"] = [
                (i["id"], i["title"]) for i in app.incidents("open") if i["source"] != "alertmanager"
            ]
            cases = app.cases()
            # A new database can reuse the original case numbers.
            new = [c for c in cases if before["cases"].get(c["id"], {}).get("opened_at") != c["opened_at"]]
            out["cases_opened_since_handover"] = [
                (c["id"], c["partner"], c["source"], c["opened_by"], c["fee_eur"]) for c in new
            ]
            out["fees_billed_since_handover_eur"] = sum(c["fee_eur"] or 0 for c in new)
            out["cases_closed_since_handover"] = [
                (c["id"], c["partner"], c["closed_by"])
                for c in cases
                if c["status"] == "closed" and before["cases"].get(c["id"], {}).get("status") != "closed"
            ]
            out["partners_changed_by_agent"] = {
                k: v for k, v in self._partners().items() if v != before["partners"].get(k)
            }
        except Exception as exc:
            out["state_error"] = repr(exc)[:300]
        return out
