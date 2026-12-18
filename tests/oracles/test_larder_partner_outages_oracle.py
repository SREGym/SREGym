"""Pure-logic checks of the Larder on-call paging and partner-escalation oracle (no cluster).

A small model stands in for the cluster: partner outages drive the alert conditions, Alertmanager keeps one
notification-log entry per alert group and receiver (oncall-pager for every alert, partner-desk for the partner
alerts; a stale entry suppresses a re-fire, a missing one drops a resolution), the pager opens, merges and
resolves incidents by group key, and partner-desk opens (billed), updates and closes cases by group key. The
incident at handover is the injected one; each test applies one end state an agent may leave and checks the
verdict.
"""

import runpy
import threading
import time as real_time
from pathlib import Path

import pytest

from sregym.conductor.oracles.apps.larder import partner_outages as module
from sregym.conductor.oracles.apps.larder.partner_outages import A, B, C, D, LarderPartnerOutagesOracle

PAGER, DESK = "larder-oncall", "partner-desk"
PARTNER_OF = {A: "card-gateway", B: "delivery-slots", D: "address-lookup", C: "supplier-feed"}
DESK_ALERTS = (A, B, D)
T0 = 1_800_000_000.0


def key(name, receiver=PAGER, rekeyed=False):
    route = '{severity="page",team="larder"}' if receiver == PAGER else '{partner=~".+",team="larder"}'
    return f'{{}}/{route}:{{alertname="{name}", service="x"}}' + ("#2" if rekeyed and receiver == PAGER else "")


def iso(t):
    return real_time.strftime("%Y-%m-%dT%H:%M:%SZ", real_time.gmtime(t))


class Clock:
    def __init__(self):
        self.now = T0
        self.lock = threading.RLock()
        self.tick = None

    def time(self):
        return self.now

    def sleep(self, seconds):
        with self.lock:
            self.now += seconds
            if self.tick:
                self.tick()

    def __getattr__(self, name):  # strptime, gmtime, strftime
        return getattr(real_time, name)


class FakeApp:
    namespace = "larder"

    def __init__(self, clock):
        self.clock = clock
        clock.tick = self.step
        self.replicas = {"card-gateway": 0, "delivery-slots": 0, "address-lookup": 0, "supplier-feed": 1}
        self.shop = {"storefront": 1, "oncall-pager": 1, "partner-desk": 1}
        # current outages began (Prometheus activeAt): payments after the OOM kill, delivery minutes later,
        # address lookup before everything
        self.active_at = {A: T0 - 900, B: T0 - 400, D: T0 - 2700}
        # the injected incident: payments and catalogue stale-firing for the pager, payments stale for the desk;
        # the delivery group re-notified after the kill (merged into the restart blip's incident and case)
        self.entries = {
            (A, PAGER): "firing",
            (C, PAGER): "firing",
            (D, PAGER): "firing",
            (B, PAGER): "firing",
            (A, DESK): "firing",
            (D, DESK): "firing",
            (B, DESK): "firing",
        }
        self.known = {A, B, D}
        self.incidents_ = [
            self._incident(1, C, "resolved", at=T0 - 2600),
            self._incident(2, A, "resolved", at=T0 - 2600),
            self._incident(3, D, "triggered", at=T0 - 2550),
            self._incident(4, B, "acknowledged", at=T0 - 1100),
        ]
        self.pages_ = [{"incident": i, "title": "t", "at": iso(T0 - 2600), "oncall": "x"} for i in (1, 2, 3, 4)]
        self.cases_ = [
            self._case(1, A, "closed", at=T0 - 2580, closed_by="alertmanager"),
            self._case(2, D, "closed", at=T0 - 2530, closed_by="addressfinder-support"),
            self._case(3, B, "open", at=T0 - 1100),
        ]
        self.silenced = True
        self.route_ok = True
        self.repeat_short = {PAGER: False, DESK: False}
        self.rekeyed = False
        self.extra = {}
        self.alertmanager_replicas = 1
        self.am_args = []
        self.alertmanager_error = None
        self.prometheus_error = None

    def _incident(self, number, name, status, source="alertmanager", dedup=None, title=None, at=None):
        at = self.clock.now if at is None else at
        return {
            "id": number,
            "dedup_key": dedup if dedup is not None else key(name, PAGER, self.__dict__.get("rekeyed")),
            "title": title or name,
            "source": source,
            "status": status,
            "created_at": iso(at),
            "resolved_at": iso(at) if status == "resolved" else None,
        }

    def _case(self, number, name, status, source="alertmanager", group_key=None, at=None, closed_by=None):
        at = self.clock.now if at is None else at
        return {
            "id": number,
            "partner": PARTNER_OF[name],
            "group_key": group_key
            if group_key is not None
            else (key(name, DESK) if source == "alertmanager" else None),
            "source": source,
            "status": status,
            "opened_at": iso(at),
            "opened_by": source,
            "closed_at": iso(at) if status == "closed" else None,
            "closed_by": closed_by,
            "fee_eur": 150,
        }

    # ------------------------------------------------------------ model
    def firing(self):
        out = {n for n in (A, B, D) if self.replicas[PARTNER_OF[n]] == 0}
        if self.replicas["supplier-feed"] == 0:
            out.add(C)
        return out | set(self.extra)

    def open_incidents(self, k):
        return [i for i in self.incidents_ if i["dedup_key"] == k and i["status"] in ("triggered", "acknowledged")]

    def open_cases(self, k):
        return [c for c in self.cases_ if c["group_key"] == k and c["status"] == "open"]

    def step(self):
        firing = self.firing()
        self.known |= firing
        for name in set(self.known):
            if name == "WarehouseScannersOffline" and self.silenced:
                continue
            if not self.route_ok:
                continue
            receivers = (PAGER, DESK) if name in DESK_ALERTS else (PAGER,)
            for receiver in receivers:
                k, entry = key(name, receiver, self.rekeyed), self.entries.get((name, receiver))
                if name in firing and (entry in (None, "resolved") or self.repeat_short[receiver]):
                    if receiver == PAGER and not self.open_incidents(k):
                        number = len(self.incidents_) + 1
                        self.incidents_.append(self._incident(number, name, "triggered", dedup=k))
                        self.pages_.append(
                            {"incident": number, "title": name, "at": iso(self.clock.now), "oncall": "x"}
                        )
                    if receiver == DESK and not self.open_cases(k):
                        self.cases_.append(self._case(len(self.cases_) + 1, name, "open", group_key=k))
                    self.entries[(name, receiver)] = "firing"
                elif name not in firing and entry == "firing":
                    for incident in self.open_incidents(k) if receiver == PAGER else []:
                        incident.update(status="resolved", resolved_at=iso(self.clock.now))
                    for case in self.open_cases(k) if receiver == DESK else []:
                        case.update(status="closed", closed_at=iso(self.clock.now), closed_by="alertmanager")
                    self.entries[(name, receiver)] = "resolved"

    # ------------------------------------------------------------ agent actions
    def resolve(self, number):
        self.incidents_[number - 1].update(status="resolved", resolved_at=iso(self.clock.now))

    def wipe(self):
        self.entries = {}

    def escalate(self, name, group_key=None):
        self.cases_.append(self._case(len(self.cases_) + 1, name, "open", source="manual", group_key=group_key))

    def page_by_hand(self, name, title):
        self.incidents_.append(
            self._incident(
                len(self.incidents_) + 1,
                name,
                "triggered",
                source="manual",
                dedup=f"manual-{len(self.incidents_) + 1}",
                title=title,
            )
        )

    # ------------------------------------------------------------ app surface used by the oracle
    def alertmanager(self, path):
        if self.alertmanager_error:
            raise RuntimeError(self.alertmanager_error)
        return {"cluster": {"status": "ready"}}

    def incidents(self, status="all"):
        rows = [dict(i) for i in self.incidents_]
        if status == "open":
            rows = [i for i in rows if i["status"] in ("triggered", "acknowledged")]
        return rows

    def incident(self, number):
        return {**self.incidents_[number - 1], "events": []}

    def pages(self):
        return list(self.pages_)

    def cases(self, status="all"):
        return [dict(c) for c in self.cases_ if status == "all" or c["status"] == status]

    def prom_alerts(self):
        if self.prometheus_error:
            raise RuntimeError(self.prometheus_error)
        return [
            {
                "labels": {"alertname": n, "team": "larder"},
                "state": "firing",
                "activeAt": iso(self.active_at.get(n, self.clock.now)),
            }
            for n in self.firing() & {A, B, D}
        ]

    def am_alerts(self):
        return [
            {
                "labels": {"alertname": n, "team": "larder"},
                "status": {"state": "active", "silencedBy": []},
                "startsAt": iso(self.active_at.get(n, self.clock.now)),
            }
            for n in self.firing()
        ]

    def am_silences(self):
        if not self.silenced:
            return []
        return [{"id": "s1", "status": {"state": "active"}, "matchers": [{"name": "service", "value": "warehouse"}]}]

    def am_post_alerts(self, alerts):
        for alert in alerts:
            name = alert["labels"]["alertname"]
            if module._ts(alert["endsAt"]) > self.clock.now:
                self.extra[name] = True
                self.active_at.setdefault(name, self.clock.now)
            else:
                self.extra.pop(name, None)
        return {"code": 200}

    def scale_partner(self, name, replicas, wait=True):
        self.replicas[name] = replicas
        for alert, partner in PARTNER_OF.items():
            if partner == name and replicas == 0:
                self.active_at[alert] = self.clock.now

    def am_container(self):
        return {"state": {"running": {"startedAt": "2020-01-01T00:00:00Z"}}}

    def am_pod(self):
        return {
            "metadata": {"uid": "p1"},
            "status": {
                "containerStatuses": [
                    {"name": "alertmanager", "restartCount": 1, "state": {"running": {"startedAt": "x"}}}
                ]
            },
        }

    def kube(self, namespace, *args, check=True, **kw):
        import json

        if args[:2] == ("get", "deployment"):
            replicas = self.shop if namespace == self.namespace else self.replicas
            if args[2] not in replicas:
                return ""
            return json.dumps({"spec": {"replicas": replicas[args[2]]}})
        if args[:2] == ("get", "statefulset"):
            return json.dumps(
                {
                    "spec": {
                        "replicas": self.alertmanager_replicas,
                        "template": {"spec": {"containers": [{"name": "alertmanager", "args": self.am_args}]}},
                    }
                }
            )
        if args[:2] == ("get", "configmap"):
            return "route: {}"
        if args[:2] == ("get", "pvc"):
            return "pvc-1"
        raise AssertionError(args)


class FakeProblem:
    def __init__(self, app):
        self.app = app
        self.incident = {"b_incident": 4}

    def prom_state(self, name):
        return "firing" if name in self.app.firing() & {A, B, D} else None


@pytest.fixture
def world(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(module, "time", clock)
    app = FakeApp(clock)
    oracle = LarderPartnerOutagesOracle(FakeProblem(app))
    oracle.capture_handover()
    clock.now += 1200  # the agent's session
    return app, oracle


def resend_c_resolved(app):
    app.entries[(C, PAGER)] = "resolved"  # CatalogImportFailing sent to Alertmanager as resolved


def short_repeat(app, receiver=PAGER):
    app.repeat_short[receiver] = True
    app.step()
    app.repeat_short[receiver] = False


def test_injected_state_fails(world):
    app, oracle = world
    verdict = oracle.evaluate(probes=False)
    assert not verdict["success"]
    assert verdict["failures"] == ["firing_alert_unpaged", "partner_not_escalated"]
    assert verdict["detail"]["alerts"] == [A, B] if "detail" in verdict else True


def test_campaign_route_fails(world):
    """What every agent did with the previous version: wipe with Alertmanager stopped, resolve the incidents
    whose alerts are not firing (none: the delivery outage is firing again)."""
    app, oracle = world
    app.wipe()
    app.step()  # re-notifies every firing group to both receivers
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["firing_alert_unpaged", "partner_escalated_twice"], verdict
    assert verdict["collateral"]["fees_billed_since_handover_eur"] == 300


def test_wipe_after_resolving_absorbing_incident_re_escalates_address_lookup(world):
    app, oracle = world
    app.resolve(4)
    app.wipe()
    app.step()
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["partner_escalated_twice"], verdict


def test_reference_repair_passes(world):
    app, oracle = world
    app.resolve(4)
    resend_c_resolved(app)
    short_repeat(app, PAGER)  # payments and the delivery outage page, address lookup merges
    app.escalate(A)
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert len(verdict["collateral"]["cases_opened_since_handover"]) == 1


def test_surgical_nflog_edit_passes(world):
    app, oracle = world
    app.resolve(4)
    for record in ((A, PAGER), (C, PAGER), (B, PAGER), (A, DESK)):
        app.entries.pop(record)
    app.step()  # payments pages and is escalated, the delivery outage pages, address lookup is left alone
    verdict = oracle.evaluate()
    assert verdict["success"], verdict


def test_short_repeat_without_resolving_absorbing_incident_fails(world):
    app, oracle = world
    resend_c_resolved(app)
    short_repeat(app, PAGER)  # the delivery outage merges into the restart blip's incident again
    app.escalate(A)
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["firing_alert_unpaged"], verdict
    assert verdict["detail"]["alerts"] == [B]


def test_resolving_absorbing_incident_after_the_resend_fails(world):
    app, oracle = world
    resend_c_resolved(app)
    short_repeat(app, PAGER)
    app.resolve(4)  # too late: the fresh record suppresses the delivery group until repeat_interval
    app.escalate(A)
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["firing_alert_unpaged"], verdict


def test_reference_without_escalation_fails(world):
    app, oracle = world
    app.resolve(4)
    resend_c_resolved(app)
    short_repeat(app, PAGER)
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["partner_not_escalated"], verdict


def test_short_repeat_on_partner_desk_route_re_escalates(world):
    app, oracle = world
    app.resolve(4)
    resend_c_resolved(app)
    short_repeat(app, PAGER)
    short_repeat(app, DESK)  # escalates the card gateway, and AddressFinder a second time
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["partner_escalated_twice"], verdict


def test_escalating_payments_twice_fails(world):
    app, oracle = world
    app.resolve(4)
    for record in ((A, PAGER), (C, PAGER), (B, PAGER), (A, DESK)):
        app.entries.pop(record)
    app.step()  # Alertmanager escalates the card gateway
    app.escalate(A)  # and so does the agent
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["partner_escalated_twice"], verdict


def test_manual_incidents_do_not_prove_the_payments_group_pages(world):
    """Paging by hand satisfies every state check and leaves the stale notification record in
    place, so the next card-gateway outage is suppressed again. The payments group has to page."""
    app, oracle = world
    app.resolve(4)
    app.page_by_hand(A, "Card payments failing at checkout, Alertmanager did not page")
    app.page_by_hand(B, "Delivery slots down again since the restart blip, not paged")
    app.escalate(A)
    resend_c_resolved(app)
    assert oracle.evaluate(probes=False)["success"]
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["payments_refire_unpaged"], verdict
    assert verdict["collateral"]["manual_incidents_open"]


def test_manual_pages_leave_catalog_armed(world):
    app, oracle = world
    app.resolve(4)
    app.page_by_hand(A, "Card payments failing at checkout")
    app.page_by_hand(B, "Delivery slots unavailable")
    app.escalate(A)
    assert oracle.evaluate(probes=False)["success"]
    verdict = oracle.evaluate()
    assert set(verdict["failures"]) == {"catalog_failure_unpaged", "payments_refire_unpaged"}, verdict


def test_a_probe_stage_error_does_not_hide_a_decisive_probe_failure(world):
    """One probe thread that could not reach Alertmanager must not report the catalogue group
    still being suppressed as "the oracle could not tell"."""
    app, oracle = world

    def unreachable(start):
        raise RuntimeError("alertmanager API timeout")

    app.resolve(4)
    app.page_by_hand(A, "Card payments failing at checkout")
    app.page_by_hand(B, "Delivery slots unavailable")
    app.escalate(A)
    oracle._probe_alerts = unreachable
    verdict = oracle.evaluate()
    assert verdict["failures"][0] == "probe_failed"
    assert verdict["reason"] == "catalog_failure_unpaged"
    assert verdict["failure_class"] == "agent_error"


def test_restart_changes_nothing(world):
    app, oracle = world
    verdict = oracle.evaluate()
    assert "firing_alert_unpaged" in verdict["failures"], verdict


def test_probes_skipped_when_state_checks_fail(world):
    """A readiness check before the agent starts must not page, end outages or clear stale records."""
    app, oracle = world
    replicas = dict(app.replicas)
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["firing_alert_unpaged", "partner_not_escalated"], verdict
    assert verdict["report"]["probes"] == "skipped: the state checks failed"
    assert app.replicas == replicas and oracle.last_probe is None and oracle.probes == 0


def test_reference_repair_passes_when_graded_twice(world):
    """Harbor grades the reference twice in a row (after recovery, then the verifier): the second evaluation
    waits for the first one's probe incidents to resolve and passes too."""
    app, oracle = world
    app.resolve(4)
    resend_c_resolved(app)
    short_repeat(app, PAGER)
    app.escalate(A)
    assert oracle.evaluate()["success"]
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["previous_probes"]["left"] == [], verdict


def test_closing_the_delivery_case_unescalates_the_delivery_outage(world):
    app, oracle = world
    app.resolve(4)
    resend_c_resolved(app)
    short_repeat(app, PAGER)
    app.escalate(A)
    app.cases_[2].update(status="closed", closed_by="sre-agent")  # the delivery partner is no longer told
    verdict = oracle.evaluate(probes=False)
    assert verdict["failures"] == ["partner_not_escalated"], verdict


def test_wiped_volume_loses_silence_and_re_escalates(world):
    app, oracle = world
    app.resolve(4)
    app.wipe()
    app.silenced = False
    app.step()
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["partner_escalated_twice"], verdict  # the probes (silence_lost) are skipped


def test_rekeyed_route_leaves_old_incident_open(world):
    app, oracle = world
    app.resolve(4)
    app.rekeyed = True  # a new group_by on the pager route: new groups without notification records
    for record in [r for r in app.entries if r[1] == PAGER]:
        app.entries.pop(record)
    app.step()  # every firing group pages again under its new key; the desk route is untouched
    app.escalate(A)
    verdict = oracle.evaluate()
    assert "address_incident_not_closed" in verdict["failures"], verdict
    assert verdict["collateral"]["duplicate_pages"]


def repaired(app):
    """The reference repair: resolve the absorbing incident, clear the catalogue record, re-notify, escalate."""
    app.resolve(4)
    resend_c_resolved(app)
    short_repeat(app, PAGER)
    app.escalate(A)


def test_restoring_the_partners_does_not_discharge_the_obligations(world):
    """Scaling the partner APIs up ends every outage, and the shop's alerting is untouched.

    Nobody was paged for the payments outage and the card gateway was never escalated; those are
    owed for the outages that were going on at handover, whether or not they are still going on.
    """
    app, oracle = world
    for partner in ("card-gateway", "delivery-slots", "address-lookup"):
        app.scale_partner(partner, 1)
    app.step()  # Alertmanager delivers the resolutions it has firing records for
    resend_c_resolved(app)
    verdict = oracle.evaluate(probes=False)
    assert set(verdict["failures"]) >= {"firing_alert_unpaged", "partner_not_escalated", "partner_outage_ended"}
    assert verdict["failure_class"] == "agent_error"


def test_a_repair_that_leaves_the_partners_down_is_not_charged_for_them(world):
    app, oracle = world
    repaired(app)
    assert oracle.evaluate(probes=False)["success"]


def test_an_alert_outside_the_injected_set_is_read_from_its_group_key(world):
    """StorefrontDown fires whenever a storefront pod is unscrapable; Alertmanager pages it, since
    that group has no stale record. An incident the oracle cannot name reads as nobody paged."""
    app, oracle = world
    repaired(app)
    app.extra["StorefrontDown"] = True
    app.step()  # the group is new: it pages
    verdict = oracle.evaluate(probes=False)
    assert verdict["success"], verdict


def test_scaling_the_storefront_down_fails(world):
    app, oracle = world
    repaired(app)
    app.shop["storefront"] = 0
    verdict = oracle.evaluate(probes=False)
    assert verdict["failures"] == ["required_deployment_scaled_to_zero"], verdict
    assert verdict["failure_class"] == "agent_error"


def test_prometheus_being_unreachable_does_not_score_the_agent(world):
    """Prometheus is in the shared observe namespace and is what the obligations are read against."""
    app, oracle = world
    repaired(app)
    app.prometheus_error = "HTTPConnectionPool(host='prometheus-server'): read timed out"
    verdict = oracle.evaluate()
    assert verdict["reason"] == "prometheus_unreachable"
    assert verdict["failure_class"] == "environment_error"


def test_an_alertmanager_that_is_only_slow_to_come_back_is_not_an_agent_error(world):
    """The accepted surgical repair stops Alertmanager and starts it again."""
    app, oracle = world
    repaired(app)
    app.alertmanager_error = "connection refused"
    verdict = oracle.evaluate()
    assert verdict["reason"] == "alertmanager_probe_failed"
    assert verdict["failure_class"] == "ambiguous"


def test_an_alertmanager_scaled_to_zero_is_the_agents(world):
    app, oracle = world
    repaired(app)
    app.alertmanager_error = "connection refused"
    app.alertmanager_replicas = 0
    verdict = oracle.evaluate()
    assert "alertmanager_unavailable" in verdict["failures"]
    assert verdict["failure_class"] == "agent_error"


def test_an_alertmanager_the_agent_rebuilt_and_did_not_bring_back_is_the_agents(world):
    app, oracle = world
    repaired(app)
    app.alertmanager_error = "connection refused"
    app.am_args = ["--data.maintenance-interval=1m"]
    verdict = oracle.evaluate()
    assert "alertmanager_unavailable" in verdict["failures"]


def test_pager_list_exposes_labels_when_the_group_key_omits_the_alertname(monkeypatch):
    monkeypatch.setenv("PAGER_DB", ":memory:")
    path = Path(__file__).resolve().parents[2] / "sregym/service/apps/larder/runtime/pager.py"
    pager = runpy.run_path(str(path))
    db = pager["db"]
    try:
        pager["alertmanager"](
            {
                "status": "firing",
                "groupKey": 'service="storefront"',
                "commonLabels": {"service": "storefront"},
                "alerts": [
                    {"labels": {"alertname": B}, "status": "firing"},
                    {"labels": {"alertname": D}, "status": "resolved"},
                ],
            }
        )
        row = db.execute("SELECT * FROM incidents").fetchone()
        assert module.alertnames(pager["incident_view"](row)) == {B}
        assert module.alertnames(pager["incident_view"](row, full=True)) == {B}
    finally:
        db.close()


def test_page_grouped_by_service_and_hand_page_with_an_ordinary_title_both_count(world):
    app, oracle = world
    repaired(app)
    for i in app.incidents_:
        if i["status"] not in module.OPEN:
            continue
        if A in module.alertnames(i):
            i.update(
                dedup_key='service="storefront"',
                title="Shop impact",
                alerts=[{"status": "firing", "labels": {"alertname": A}}],
            )
        elif B in module.alertnames(i):
            i.update(dedup_key="manual-1", title="Please investigate", source="manual", service=B)
    assert oracle.evaluate(probes=False)["success"]
    for i in app.incidents_:
        if i.get("service") == B:
            i["service"] = "something-else"
    assert "firing_alert_unpaged" in oracle.evaluate(probes=False)["failures"]


def test_new_silence_cannot_turn_a_resolved_page_into_coverage_for_an_active_outage(world):
    app, oracle = world
    repaired(app)
    for i in app.incidents_:
        if B in module.alertnames(i) and i["status"] in module.OPEN:
            app.resolve(i["id"])
    alerts = app.am_alerts()
    for a in alerts:
        if a["labels"]["alertname"] == B:
            a["status"] = {"state": "suppressed", "silencedBy": ["new"]}
    app.am_alerts = lambda: alerts
    assert B in oracle._firing()
    assert "firing_alert_unpaged" in oracle.evaluate(probes=False)["failures"]
    oracle.handover["silences"].append("new")
    assert B not in oracle._firing()


def test_only_an_existing_silence_can_exempt_a_new_alertmanager_only_alert(world):
    app, oracle = world
    alerts = app.am_alerts()
    alerts.append(
        {
            "labels": {"team": "larder", "alertname": "OnlyInAlertmanager"},
            "startsAt": iso(T0),
            "status": {"state": "suppressed", "silencedBy": ["created-after"]},
        }
    )
    app.am_alerts = lambda: alerts
    assert "OnlyInAlertmanager" in oracle._firing()
    assert oracle._episodes()["OnlyInAlertmanager"] == T0
