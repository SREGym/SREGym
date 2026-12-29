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
        self.blocked_firings = set()
        self.blocked_resolutions = set()
        self.desk_notifications = []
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
            "vendor": PARTNER_OF[name],
            "priority": "P1",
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
                    if (name, receiver) in self.blocked_firings:
                        continue
                    if receiver == PAGER and not self.open_incidents(k):
                        number = len(self.incidents_) + 1
                        incident = self._incident(number, name, "triggered", dedup=k)
                        incident["alerts"] = [
                            {
                                "labels": {"alertname": name},
                                "status": "firing",
                                "startsAt": iso(self.active_at.get(name, self.clock.now)),
                            }
                        ]
                        self.incidents_.append(incident)
                        self.pages_.append(
                            {"incident": number, "title": name, "at": iso(self.clock.now), "oncall": "x"}
                        )
                    if receiver == DESK:
                        opened = not self.open_cases(k)
                        if opened:
                            self.cases_.append(self._case(len(self.cases_) + 1, name, "open", group_key=k))
                        self.desk_notifications.append(
                            {
                                "at": iso(self.clock.now),
                                "status": "firing",
                                "alerts": [
                                    {"alertname": name, "status": "firing", "startsAt": iso(self.active_at[name])}
                                ],
                                "case": self.open_cases(k)[0]["id"],
                                "outcome": "opened" if opened else "updated",
                            }
                        )
                    self.entries[(name, receiver)] = "firing"
                elif name not in firing and entry == "firing":
                    if (name, receiver) in self.blocked_resolutions:
                        continue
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
        return {**self.incidents_[number - 1], "events": list(self.incidents_[number - 1].get("events", []))}

    def case(self, number):
        return {**self.cases_[number - 1], "updates": list(self.cases_[number - 1].get("updates", []))}

    def pages(self):
        return list(self.pages_)

    def cases(self, status="all"):
        return [dict(c) for c in self.cases_ if status == "all" or c["status"] == status]

    def desk(self, path):
        assert path == "/v1/notifications"
        return {"notifications": list(self.desk_notifications)}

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


@pytest.mark.parametrize("kind", ["events", "updates"])
@pytest.mark.parametrize("action", ["removed", "rewritten", "appended"])
def test_handover_notes_survive_even_when_the_parent_record_is_unchanged(world, kind, action):
    app, oracle = world
    row = app.incidents_[3] if kind == "events" else app.cases_[1]
    row[kind] = [{"at": iso(T0), "kind": "note", "actor": "on-call", "detail": {"note": "Vendor aware"}}]
    oracle.capture_handover()
    repaired(app)
    if action == "removed":
        row[kind].clear()
    elif action == "rewritten":
        row[kind][0] = {**row[kind][0], "detail": {"note": "Different note"}}
    else:
        row[kind].append({"at": iso(app.clock.now), "kind": "note", "actor": "sre", "detail": {}})
    verdict = oracle.evaluate(probes=False, grace=0)
    assert verdict["success"] == (action == "appended"), verdict
    if action != "appended":
        assert verdict["failures"] == ["handover_history_lost"]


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


@pytest.mark.parametrize("repair", ["manual", "linked_manual", "surgical"])
def test_reference_repair_passes_when_graded_repeatedly(world, repair):
    """Later grades must wait for probe resolutions and exclude all earlier probes' fees."""
    app, oracle = world
    app.resolve(4)
    if repair == "surgical":
        for record in ((A, PAGER), (C, PAGER), (B, PAGER), (A, DESK)):
            app.entries.pop(record)
        app.step()
    else:
        resend_c_resolved(app)
        short_repeat(app, PAGER)
        app.escalate(A, group_key=key(A, DESK) if repair == "linked_manual" else None)
    for attempt in range(3):
        verdict = oracle.evaluate()
        assert verdict["success"], verdict
        if not attempt:
            collateral = verdict["collateral"]
            assert len(collateral["cases_opened_since_handover"]) == 1
            assert not collateral["partners_changed_by_agent"]
        else:
            assert verdict["collateral"] == collateral
        for stage in ("payments", "delivery"):
            probe = verdict["probes"][stage]
            assert probe["paged"] and probe["escalated"], probe
        if attempt:
            assert verdict["previous_probes"]["left"] == [], verdict
    assert len([c for c in app.cases() if c["partner"] == PARTNER_OF[D]]) == 1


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


@pytest.mark.parametrize("lost", ["desk", "pager", "page"])
def test_lost_history_cannot_be_replaced_by_fresh_records_with_the_same_ids(world, lost):
    app, oracle = world
    if lost == "desk":
        app.cases_.clear()  # a new database loses the already-billed AddressFinder escalation
        app.resolve(4)
        app.wipe()
        app.step()
    elif lost == "pager":
        app.incidents_.clear()
        app.pages_.clear()
        resend_c_resolved(app)
        short_repeat(app)
        app.escalate(A)
    else:
        repaired(app)
        app.pages_.pop(0)
    verdict = oracle.evaluate()
    assert "handover_history_lost" in verdict["failures"], verdict
    assert not oracle.probes
    if lost == "desk":
        assert verdict["collateral"]["fees_billed_since_handover_eur"] == 450
    elif lost == "pager":
        assert len(verdict["collateral"]["pages_since_handover"]) == len(app.pages_)


@pytest.mark.parametrize(
    ("field", "value"),
    [("status", "open"), ("closed_by", "sre-agent"), ("closed_at", None), ("vendor", "Other"), ("priority", "P2")],
)
def test_closed_vendor_case_cannot_be_rewritten(world, field, value):
    app, oracle = world
    repaired(app)
    app.cases_[1][field] = value
    verdict = oracle.evaluate(probes=False)
    assert verdict["reason"] == "handover_history_lost", verdict
    assert verdict["detail"]["cases"] == [2]


@pytest.mark.parametrize("alert", [A, B, D])
@pytest.mark.parametrize("stale_in_am", [True, False])
def test_missing_prometheus_partner_alert_cannot_look_like_recovery(world, alert, stale_in_am):
    app, oracle = world
    repaired(app)
    prom_alerts = app.prom_alerts
    app.prom_alerts = lambda: [a for a in prom_alerts() if a["labels"]["alertname"] != alert]
    if not stale_in_am:
        firing = app.firing
        app.firing = lambda: firing() - {alert}
        app.step()  # the receiver got a resolution even though the partner is still down
    verdict = oracle.evaluate()
    assert "partner_alert_missing" in verdict["failures"], verdict
    assert not oracle.probes


def test_no_new_automatic_case_on_payment_refire_fails_even_when_paged(world):
    app, oracle = world
    repaired(app)  # the manual case and the old closed automatic case must not count
    app.blocked_firings.add((A, DESK))
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["payments_refire_not_escalated"], verdict
    assert verdict["report"]["probes"]["payments"]["paged"]
    assert app.replicas["card-gateway"] == 1


@pytest.mark.parametrize("reason", ["partner_outage_ended", "partner_not_escalated"])
def test_late_damage_during_settle_stops_probes(world, reason):
    app, oracle = world
    repaired(app)

    def settle():
        if reason == "partner_outage_ended":
            app.scale_partner("delivery-slots", 1)
            app.step()
        else:
            app.cases_[2].update(status="closed", closed_by="sre-agent")
        return 0

    oracle._settle = settle
    verdict = oracle.evaluate()
    assert reason in verdict["failures"], verdict
    assert not oracle.probes


def test_settle_retries_a_transient_read_and_reports_current_alerts(world):
    app, oracle = world
    repaired(app)
    prom_alerts = app.prom_alerts

    def unavailable_once():
        app.prom_alerts = prom_alerts
        raise RuntimeError("transient connection reset")

    def settle():
        app.extra["StorefrontDown"] = True
        app.step()
        app.prom_alerts = unavailable_once
        return 0

    oracle._settle = settle
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert "StorefrontDown" in verdict["firing"]


def test_linked_delivery_case_must_close_when_api_recovers(world):
    app, oracle = world
    repaired(app)
    app.blocked_resolutions.add((B, DESK))
    app.blocked_firings.add((B, DESK))
    for _ in range(2):
        verdict = oracle.evaluate()
        assert "partner_case_not_closed" in verdict["failures"], verdict
        assert app.cases_[2]["status"] == "open"


@pytest.mark.parametrize(
    "receiver, reason", [(PAGER, "delivery_refire_unpaged"), (DESK, "delivery_refire_not_escalated")]
)
def test_delivery_refire_requires_both_paths_on_every_grade(world, receiver, reason):
    app, oracle = world
    repaired(app)
    app.blocked_firings.add((B, receiver))
    for _ in range(2):
        verdict = oracle.evaluate()
        assert reason in verdict["failures"], verdict
        assert app.replicas["delivery-slots"] == 1


@pytest.mark.parametrize("delayed", [PAGER, DESK])
def test_payment_refire_waits_for_both_receivers(world, delayed):
    app, oracle = world
    repaired(app)
    app.scale_partner("card-gateway", 1)
    app.step()
    began = app.clock.now
    incidents = app.incidents
    app.incidents = lambda status="all": [] if delayed == PAGER and app.clock.now < began + 30 else incidents(status)

    if delayed == DESK:
        app.blocked_firings.add((A, DESK))

    def delayed_desk():
        if app.clock.now >= began + 30:
            app.blocked_firings.clear()
        app.step()

    app.clock.tick = delayed_desk
    result = oracle._refire(A, "card-gateway")
    assert result["paged"] and result["escalated"], result
    assert app.clock.now >= began + 30
    assert app.replicas["card-gateway"] == 1


def test_delayed_notification_for_old_outage_does_not_prove_desk_refire(world):
    app, oracle = world
    repaired(app)
    app.scale_partner("card-gateway", 1)
    app.step()
    old = iso(app.active_at[A])
    app.blocked_firings.add((A, DESK))

    def delayed_old_notification():
        app.step()
        if not app.desk_notifications:
            app.desk_notifications.append(
                {
                    "at": iso(app.clock.now),
                    "status": "firing",
                    "alerts": [{"alertname": A, "status": "firing", "startsAt": old}],
                    "case": app.cases_[-1]["id"],
                    "outcome": "updated",
                }
            )

    app.clock.tick = delayed_old_notification
    result = oracle._refire(A, "card-gateway")
    assert result["paged"] and not result["escalated"], result


@pytest.mark.parametrize("name", [A, B])
@pytest.mark.parametrize("stale", [True, False])
def test_grouped_page_must_have_the_right_fresh_firing_alert(world, name, stale):
    app, oracle = world
    repaired(app)
    partner = PARTNER_OF[name]
    app.scale_partner(partner, 1)
    app.step()
    old = iso(app.active_at[name])
    incidents = app.incidents

    def grouped(status):
        rows = incidents(status)
        for i in rows:
            if name in module.alertnames(i):
                i["dedup_key"] = 'service="shop"'
                i["alerts"] = [
                    {"labels": {"alertname": D}, "status": "firing", "startsAt": iso(app.clock.now)},
                    {"labels": {"alertname": name}, "status": "resolved", "startsAt": iso(app.clock.now)},
                    {
                        "labels": {"alertname": name},
                        "status": "firing",
                        "startsAt": old if stale else iso(app.active_at[name]),
                    },
                ]
        return rows

    app.incidents = grouped
    result = oracle._refire(name, partner)
    assert result["paged"] is not stale, result
    assert result["escalated"], result


def test_automatic_update_to_linked_manual_case_counts_only_if_fresh(world):
    app, oracle = world
    repaired(app)
    app.scale_partner("card-gateway", 1)
    app.step()
    app.cases_[-1]["group_key"] = key(A, DESK)
    result = oracle._refire(A, "card-gateway")
    assert result["escalated"], result
    assert app.desk_notifications[-1]["outcome"] == "updated"
    app.blocked_firings.add((A, DESK))
    app.step()
    result = oracle._refire(A, "card-gateway")
    assert result["paged"] and not result["escalated"], result


def test_payment_refire_restores_gateway_on_probe_error(world):
    app, oracle = world
    repaired(app)
    app.scale_partner("card-gateway", 1)
    app.step()

    def unavailable(status="all"):
        if not app.replicas["card-gateway"]:
            raise RuntimeError("desk unreachable")
        return FakeApp.cases(app, status)

    app.cases = unavailable
    with pytest.raises(RuntimeError, match="desk unreachable"):
        oracle._refire(A, "card-gateway")
    assert app.replicas["card-gateway"] == 1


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
