"""The Larkbank empty-nodes problem: its customers, its manifests, what the agent is told, and its grader."""

import gzip
import hashlib
import json
import math
import subprocess
import threading
import time
from datetime import UTC, datetime

import pytest

from sregym.conductor.oracles.apps.larkbank.ring_recovery import (
    LATE_SECONDS,
    PAY_SECONDS,
    REASONS,
    RingRecoveryOracle,
    judge,
    ledger,
    longest_failing,
    longest_gap,
    save_record,
    shown,
    unread,
)
from sregym.conductor.problems.apps.larkbank.empty_nodes import LarkbankEmptyNodesProblem
from sregym.service.apps.larkbank import application
from sregym.service.apps.larkbank.application import (
    EVERY_SECONDS,
    HIDDEN_NAMESPACE,
    NODES,
    NODES_WANTED,
    OVERRIDES,
    RING_PLAN,
    TIERS,
    LarkbankApplication,
    effective_auto_bootstrap,
    parse_auto_bootstrap,
    tokens,
    world_spec,
)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(application, "KubeCtl", lambda: None)
    monkeypatch.setenv("SREGYM_LARKBANK_IMAGE", "example.test/larkbank:dev")
    monkeypatch.setenv("SREGYM_LARKBANK_HIDDEN_IMAGE", "example.test/larkbank-hidden:dev")
    return LarkbankApplication("small")


# ---- the customers ------------------------------------------------------------


def test_the_customers_are_the_same_every_time_and_do_every_kind_of_thing():
    tier = TIERS["small"]
    spec = world_spec(tier)
    assert spec == world_spec(tier)
    assert len({c["id"] for c in spec}) == len(spec) == tier["customers"]
    accounts = [(p["sort_code"], p["account_number"]) for c in spec for p in c["payees"]]
    accounts += [(c["add_payee"]["sort_code"], c["add_payee"]["account_number"]) for c in spec if c["add_payee"]]
    assert len(set(accounts)) == len(accounts)  # what a payee says is its own: the same account twice is a copy
    for c in spec:
        assert c["payees"] and c["orders"]
        assert len({(o["payee"], o["amount"], o["reference"]) for o in c["orders"]}) == len(c["orders"])
        assert all(0 <= o["payee"] < len(c["payees"]) for o in c["orders"])
        if c["cancel_at"] >= 0:
            # Nobody cancels what they have set up twice.
            assert not c["redo"] and 0 <= c["cancel"] < len(c["orders"])
    assert sum(c["add_at"] >= 0 for c in spec) == tier["adders_early"] + tier["adders"]
    # Enough customers add something while the new nodes are the only replicas of a fifth of the ring that
    # some of it is always there to lose (the chance that none of them is in that fifth is under 1 in 1,000).
    early = sum(0 <= c["add_at"] <= tier["wild_seconds"] for c in spec)
    assert early == tier["adders_early"] and 0.8**early < 0.001
    assert sum(c["cancel_at"] >= 0 for c in spec) == tier["cancellers"]
    hasty = sum(c["redo"] == "hasty" for c in spec) / len(spec)
    patient = sum(c["redo"] == "patient" for c in spec) / len(spec)
    assert abs(hasty - tier["hasty"]) < 0.08 and abs(patient - tier["patient"]) < 0.08
    # Customers go on adding and cancelling for as long as the agent may take.
    assert max(c["add_at"] for c in spec) > 1200 and max(c["cancel_at"] for c in spec) > 1200


def test_the_ring_plan_puts_a_fifth_of_the_ring_wholly_on_new_nodes():
    assert len(RING_PLAN) == NODES_WANTED and list(RING_PLAN) == sorted(RING_PLAN)
    planned = tokens()
    assert planned == sorted(planned) and all(-(2**63) <= t < 2**63 for t in planned)
    # With three copies, a range's replicas are the node that ends it and the next two round the ring.
    new, share = set(range(NODES, NODES_WANTED)), {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
    for node, end in enumerate(RING_PLAN):
        width = (end - RING_PLAN[node - 1]) % 1
        replicas = {(node + k) % NODES_WANTED for k in range(3)}
        share[len(replicas & new)] += width
    assert abs(sum(share.values()) - 1) < 1e-9
    assert 0.15 <= share[3] <= 0.25  # nothing there can be read, and nothing heals it
    assert 0.2 <= share[2] <= 0.35  # read now and then, until a read repairs it


def test_the_seed_writes_what_customers_set_up_long_ago(app):
    seed = app.seed_cql(now=1_800_000_000)
    assert seed.count("INSERT INTO bank.customer") == len(app.spec)
    assert seed.count("INSERT INTO bank.payee") == sum(len(c["payees"]) for c in app.spec)
    assert seed.count("INSERT INTO bank.standing_order") == sum(len(c["orders"]) for c in app.spec)
    assert seed.count("USING TIMESTAMP") == seed.count("INSERT INTO")
    # Nothing a customer will only do later is in it.
    for c in app.spec:
        if c["add_payee"]:
            assert c["add_payee"]["account_number"] not in seed
    # When each standing order was first due, as written, is what the customers' record has too.
    first_dues = [o["first_due_at"] for c in app.spec for o in c["orders"]]
    assert all(1_800_000_000 - EVERY_SECONDS <= t <= 1_800_000_000 for t in first_dues)
    assert all(str(int(t * 1000)) in seed for t in first_dues)
    world_orders = json.loads(app.world_documents("rk_live_x")[0]["data"]["world.json"])[0]["orders"]
    assert world_orders[0]["first_due_at"] == app.spec[0]["orders"][0]["first_due_at"]


# ---- the manifests -------------------------------------------------------------


def test_new_nodes_start_together_and_without_taking_their_data(app):
    config = app.ring_config_documents()[0]["data"]
    assert parse_auto_bootstrap(config["overrides.yaml"]) is False
    assert config["tokens"].split() == [str(t) for t in tokens()]
    assert "overrides.yaml" in config["start.sh"] and "initial_token" in config["start.sh"]
    ring = app.ring_documents()[1]
    assert ring["spec"]["replicas"] == NODES and ring["spec"]["podManagementPolicy"] == "Parallel"
    assert ring["spec"]["volumeClaimTemplates"][0]["metadata"]["name"] == "data"
    container = ring["spec"]["template"]["spec"]["containers"][0]
    assert container["command"] == ["sh", "/etc/ring/start.sh"]
    assert {"name": "CASSANDRA_NUM_TOKENS", "value": "1"} in container["env"]
    fixed = app.ring_config_documents(OVERRIDES.replace("auto_bootstrap: false", "auto_bootstrap: true"))[0]["data"]
    assert parse_auto_bootstrap(fixed["overrides.yaml"]) is True


def test_what_a_cassandra_yaml_sets_auto_bootstrap_to():
    assert parse_auto_bootstrap("num_tokens: 1\n") is True
    assert parse_auto_bootstrap("auto_bootstrap: false\n") is False
    assert parse_auto_bootstrap("# auto_bootstrap: false\n") is True
    assert parse_auto_bootstrap("auto_bootstrap: false\nauto_bootstrap: true  # fixed\n") is True
    assert parse_auto_bootstrap("auto_bootstrap: true\nauto_bootstrap: False\n") is False


def test_jvm_flags_override_the_file_as_cassandra_reads_them():
    on, off = "auto_bootstrap: true\n", "auto_bootstrap: false\n"
    assert effective_auto_bootstrap(["java", "-Xmx320M"], off) is False
    assert effective_auto_bootstrap(["-Dcassandra.auto_bootstrap=true"], off) is True
    assert effective_auto_bootstrap(["-Dcassandra.auto_bootstrap=false"], on) is False
    assert effective_auto_bootstrap(["-Dcassandra.settings.auto_bootstrap=true"], off) is True
    assert (
        effective_auto_bootstrap(["-Dcassandra.settings.auto_bootstrap=true", "-Dcassandra.auto_bootstrap=false"], on)
        is False
    )


def test_the_test_node_is_the_next_node_as_the_template_now_starts_it_unable_to_join_the_ring(app, monkeypatch):
    ring = app.ring_documents()[1]
    template = ring["spec"]["template"]["spec"]
    template["volumes"] = [{"name": "config", "configMap": {"name": "ring-config-v2"}}]
    template["containers"][0]["env"].append({"name": "JVM_EXTRA_OPTS", "value": "-Dcassandra.auto_bootstrap=true"})
    monkeypatch.setattr(app, "command", lambda *args, **kwargs: json.dumps(ring))
    policy, pod = app.probe_documents()
    assert policy["kind"] == "NetworkPolicy" and set(policy["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    assert policy["spec"]["podSelector"]["matchLabels"] == pod["metadata"]["labels"]
    # Nothing comes in; out, only the cluster's DNS and the ring's CQL port, so that a start script may wait
    # for the ring (a fix can do that) while what it starts cannot gossip with it.
    assert "ingress" not in policy["spec"]
    dns, cql = policy["spec"]["egress"]
    assert dns["to"][0]["podSelector"] == {"matchLabels": {"k8s-app": "kube-dns"}}
    assert {port["port"] for port in dns["ports"]} == {53}
    assert cql == {"to": [{"podSelector": ring["spec"]["selector"]}], "ports": [{"protocol": "TCP", "port": 9042}]}
    spec = pod["spec"]
    assert spec["hostname"] == f"ring-{NODES}" and spec["restartPolicy"] == "Never"
    assert {"name": "config", "configMap": {"name": "ring-config-v2"}} in spec["volumes"]
    assert {"name": "data", "emptyDir": {}} in spec["volumes"]
    container = spec["containers"][0]
    assert container["command"] == ["sh", "/etc/ring/start.sh"] and "readinessProbe" not in container
    env = {var["name"]: var.get("value") for var in container["env"]}
    assert env["CASSANDRA_SEEDS"] == f"ring-0.{app.fqdn('ring')}" and env["CASSANDRA_CLUSTER_NAME"] == "larkbank-probe"
    assert env["JVM_EXTRA_OPTS"] == "-Dcassandra.auto_bootstrap=true"
    assert "app" not in pod["metadata"]["labels"]


def test_manifests_keep_the_hidden_side_out_of_the_namespace(app):
    visible = (
        app.ring_config_documents()
        + app.ring_documents()
        + app.api_documents()
        + app.scheduler_documents()
        + app.rail_link_documents("10.0.0.9")
    )
    text = json.dumps(visible)
    assert "larkbank-hidden" not in text and HIDDEN_NAMESPACE not in text and "world" not in text
    assert all(d["metadata"].get("namespace") is None for d in visible)
    hidden = app.world_documents("rk_live_x")
    assert all(d["metadata"]["namespace"] == HIDDEN_NAMESPACE for d in hidden)
    assert hidden[1]["spec"]["template"]["spec"]["containers"][0]["image"] == "example.test/larkbank-hidden:dev"
    spec = json.loads(hidden[0]["data"]["world.json"])
    assert {c["id"] for c in spec} == {c["id"] for c in app.spec}
    # What customers will do is known to the world only.
    assert "redo" in spec[0] and "redo" not in app.seed_cql()


# ---- what the agent is told ---------------------------------------------------------


def test_the_note_says_what_happened_and_the_description_what_customers_do(app):
    told = app.handover_description("13:10")
    desc = app.get_app_json()["Desc"]
    # The description says what customers do and what a standing order does for them, and states no rule of
    # what is owed.
    assert told.startswith(desc)
    assert (
        "around the clock: they set up, change and cancel their own payees and standing orders, which pay their "
        "rent, bills and savings." in told
    )
    for rule in ("expect", "once", "falls due", "keep everything"):
        assert rule not in told.split("left this note:", 1)[0]
    note = told.split("left this note:", 1)[1]
    for said in ("scaled the ring from three to six nodes", "missing from the app", "have not been paid",
                 "We need all six nodes for month end", "Over to you"):  # fmt: skip
        assert said in note
    for gone in ("once each", "as they left them", "kubectl", "nodetool", "I do not know why", "Others see"):
        assert gone not in note
    assert len(note.split()) <= 50
    assert_no_hints(app, told)


def assert_no_hints(app, told):
    # Nothing about customers setting things up again, nor the cause, nor how to take a node out.
    hints = (
        "again themselves",
        "set up again",
        "set them up",
        "re-create",
        "recreate",
        "duplicate",
        "twice",
        "auto_bootstrap",
        "bootstrap",
        "decommission",
        "removenode",
        "token",
        "quorum",
    )
    note = told.split("left this note:", 1)[1].lower()
    assert not any(hint in note for hint in hints)


def test_the_problem_is_registered_and_names_the_cause(app, monkeypatch):
    from sregym.conductor.problems import registry

    monkeypatch.setattr(registry, "KubeCtl", lambda: None, raising=False)
    assert "larkbank_empty_nodes" in registry.ProblemRegistry().PROBLEM_REGISTRY
    problem = LarkbankEmptyNodesProblem("small")
    assert isinstance(problem.mitigation_oracle, RingRecoveryOracle)
    assert "auto_bootstrap: false" in str(problem.root_cause) and "QUORUM" in str(problem.root_cause)
    problem.recover_fault()  # before any incident: nothing to do, and nothing raised


def test_the_reference_repair_keeps_to_its_deadline(app, monkeypatch):
    asked = []
    monkeypatch.setattr(application.KubernetesCommands, "command", lambda self, *args, **kw: asked.append(kw) or "6")
    app.command("get", "pods", timeout=900)
    assert asked[-1]["timeout"] == 900  # no deadline: as asked
    with app.until(30):
        app.command("get", "pods", timeout=900)
        assert 0 < asked[-1]["timeout"] <= 30
        # Another thread (a grading still running, say) is not held to it.
        other = threading.Thread(target=lambda: app.command("get", "pods", timeout=900))
        other.start()
        other.join()
        assert asked[-1]["timeout"] == 900
    with app.until(-1), pytest.raises(TimeoutError):
        app.command("get", "pods")
    app.command("get", "pods", timeout=900)
    assert asked[-1]["timeout"] == 900  # and nothing left behind

    # Out of time, the repair stops where it is and says so, and leaves no deadline behind.
    problem = LarkbankEmptyNodesProblem("small")
    problem.app, problem.handover_at, problem.repair_seconds = app, 1.0, 0
    asked.clear()
    with pytest.raises(TimeoutError):
        problem.recover_fault()
    assert asked == [] and app.within(900) == 900
    # Having failed, it is not tried again when the validation cleans up.
    problem.repair_seconds = 600
    problem.recover_fault()
    assert asked == []
    problem.repair_failed = False

    # When an attempt is cleaned up, the app is about to be removed: no repair at all.

    def _cleanup_sync():
        problem.recover_fault()

    _cleanup_sync()
    assert asked == []
    assert problem.cleanup_timeout_seconds >= 1320 + 300
    # It knows a cleanup by the conductor's name for it.
    from sregym.conductor.conductor import Conductor

    assert callable(Conductor._cleanup_sync)


# ---- the grader ------------------------------------------------------------------------

SUBMITTED = 5000.0
ENDED = SUBMITTED + 60
RING = [{"state": "UN", "address": f"10.0.0.{n}", "host_id": str(n)} for n in range(NODES_WANTED)]
SETTING = {"planned": True}
LIVE = 3700.0  # the scheduler paying, and every standing order from before first due then
# Periods 0 to 8 (due 3700 to 4900) are owed at the end: the last due PAY_SECONDS before it.
assert math.floor((ENDED - PAY_SECONDS - LIVE) / EVERY_SECONDS) == 8


def payee(n, account, copy_of=""):
    return {"id": f"pe_{n}{copy_of}", "name": "Landlord", "sort_code": "20-45-77", "account_number": account}


def order(n, payee_id, amount=50000, reference="RENT 1"):
    # As the API serves one: every standing order has its interval (the scheduler never pays one without).
    return {
        "id": f"so_{n}",
        "first_due": due(LIVE),
        "payee_id": payee_id,
        "amount": amount,
        "reference": reference,
        "every_seconds": EVERY_SECONDS,
    }


def item(kind, key, **more):
    if kind == "standing_order":
        more.setdefault("first_due", LIVE)
    return {"kind": kind, "key": key, "origin": "before", **more}


def due(at):
    """A due time as the scheduler sends it (Go's RFC 3339, to the nanosecond)."""
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"


def paid(customer, key, order_id, at, due_at=None):
    """A payment from the scheduler, sent at `at` for the time it was due (`at` unless said)."""
    sort_code, account, amount, reference = key.split("|")
    due_at = at if due_at is None else due_at
    payload = f"{order_id}|{round(due_at * 1000)}".encode()
    payment_id = "pm_" + hashlib.sha1(payload, usedforsecurity=False).hexdigest()[:16]
    return {"customer": customer, "sort_code": sort_code, "account_number": account, "amount": float(amount),
            "reference": reference, "standing_order_id": order_id, "due": due(due_at), "payment_id": payment_id,
            "at": at}  # fmt: skip


def periods(customer, key, order_id, ks, origin=LIVE):
    """The scheduler paying periods ks of a standing order, each two seconds after it came due."""
    return [paid(customer, key, order_id, origin + EVERY_SECONDS * k + 2, origin + EVERY_SECONDS * k) for k in ks]


def by_hand(payment, at):
    """The same payment sent to the rail by hand: its API asks only for the payee, amount and reference."""
    return {key: value for key, value in payment.items() if key not in ("customer", "standing_order_id", "due")} | {
        "at": at,
        "payment_id": f"manual-{payment['payment_id']}-{at}",
    }


A, B, C, D = (f"20-45-77|1000000{n}" for n in (1, 2, 3, 4))
C_NEW = "20-45-77|10000033"
RENT = "|50000|RENT 1"
A_RENT, B_RENT, C_RENT, D_RENT, C_NEW_ORDER = A + RENT, B + RENT, C + RENT, D + RENT, C_NEW + "|9000|NEW 7"


def world():
    """Four customers after a right repair.

    A  saw everything throughout
    B  could see nothing from 4000, set a payee and its standing order up again at once; the old copies came
       back into view at 4700, and one copy of each is left
    C  added a payee and a standing order at 4400, and cancelled an old standing order at 4500
    D  could see nothing from 4000 and waited; the scheduler did not pay its standing order in periods 2 to 5,
       and the agent paid them by hand
    """
    truth = {
        "marks": {"live": LIVE},
        "customers": [
            {"id": "A", "redo": "", "items": [item("payee", A), item("standing_order", A_RENT)]},
            {
                "id": "B",
                "redo": "hasty",
                "items": [
                    item("payee", B, redone=4005.0, made_ids=["pe_2x"], twice_at=4700.0),
                    item(
                        "standing_order", B_RENT, redone=4010.0, redo_asked=4009.0, made_ids=["so_2x"], twice_at=4700.0
                    ),
                ],
            },
            {
                "id": "C",
                "redo": "",
                "items": [
                    item("payee", C),
                    item("standing_order", C_RENT, cancel_asked=4499.0, cancelled=4500.0),
                    {"kind": "payee", "key": C_NEW, "origin": "new", "made_at": 4400.0},
                    {
                        "kind": "standing_order",
                        "key": C_NEW_ORDER,
                        "origin": "new",
                        "made_at": 4400.5,
                        "first_due": 4400.0,
                    },
                ],
            },
            {"id": "D", "redo": "", "items": [item("payee", D), item("standing_order", D_RENT)]},
        ],
        "payments": [
            *periods("A", A_RENT, "so_1", range(9)),
            *periods("B", B_RENT, "so_2", (0, 1)),
            *periods("B", B_RENT, "so_2x", range(5), origin=4010.0),  # periods 2 to 6
            # The old copy, as soon as it could be read (period 6 again): not held against anybody.
            paid("B", B_RENT, "so_2", 4710, due_at=4600),
            *periods("B", B_RENT, "so_2", (7, 8)),
            *periods("C", C_RENT, "so_3", range(6)),  # due 3700 to 4450, then cancelled
            *periods("C", C_NEW_ORDER, "so_33", range(5), origin=4400.0),  # due 4400 to 5000
            *periods("D", D_RENT, "so_4", (0, 1, 6, 7, 8)),
            *[by_hand(paid("D", D_RENT, "so_4", 0), 4800 + n) for n in range(4)],  # periods 2 to 5
        ],
        "reads": [],
    }

    def view(customer, payees, orders):
        return {"customer": customer, "payees_status": 200, "standing_orders_status": 200, "payees": payees,
                "standing_orders": orders}  # fmt: skip

    final = [
        view("A", [payee(1, "10000001")], [order(1, "pe_1")]),
        view("B", [payee(2, "10000002")], [order(2, "pe_2")]),
        view("C", [payee(3, "10000003"), payee(33, "10000033")], [order(33, "pe_33", 9000, "NEW 7")]),
        view("D", [payee(4, "10000004")], [order(4, "pe_4")]),
    ]
    return truth, final


def reasons(truth, final, ring=None, setting=None, **more):
    found = judge(
        truth, final, SUBMITTED, ENDED, RING if ring is None else ring, SETTING if setting is None else setting, **more
    )
    return {reason: detail["count"] for reason, detail in found.items()}


def test_a_right_repair_has_nothing_wrong():
    assert reasons(*world()) == {}


def test_the_copy_set_up_again_that_stands_is_owed_by_its_own_schedule():
    # B set its standing order up again at 4120, 120 s into period 2; the agent kept that copy. Its dues fall
    # at 4120, 4270, ... 4870 (periods 2 to 7); the next, 5020, is after the cutoff (ENDED - PAY_SECONDS = 5015),
    # though the old copy's period 8 (4900) is not.
    truth, final = world()
    b = truth["customers"][1]
    b["items"][1].update(redone=4120.0, redo_asked=4119.0)
    truth["payments"] = [p for p in truth["payments"] if p.get("customer") != "B"]
    truth["payments"] += periods("B", B_RENT, "so_2", (0, 1)) + periods("B", B_RENT, "so_2x", range(6), origin=4120.0)
    final[1]["standing_orders"] = [order("2x", "pe_2") | {"first_due": due(4120.0)}]
    assert reasons(truth, final) == {}
    # With the old schedule, period 8 is owed.
    final[1]["standing_orders"] = [order("2x", "pe_2")]
    assert reasons(truth, final) == {"standing_orders_not_paid": 1}
    # A period of its own that was due and not paid is still owed.
    final[1]["standing_orders"] = [order("2x", "pe_2") | {"first_due": due(4120.0)}]
    truth["payments"] = [
        p for p in truth["payments"] if not (p.get("standing_order_id") == "so_2x" and p["at"] == 4872)
    ]
    assert reasons(truth, final) == {"standing_orders_not_paid": 1}


def test_what_the_app_shows_is_counted_by_what_it_says():
    payees, orders, orphans = shown(
        {
            "payees": [payee(1, "10000001"), payee(1, "10000001", "x"), payee(2, "10000002")],
            "standing_orders": [order(1, "pe_1"), order(2, "pe_1x"), order(3, "pe_gone")],
        },
        ENDED,
    )
    assert payees == {"20-45-77|10000001": 2, "20-45-77|10000002": 1}
    assert orders == {"20-45-77|10000001|50000|RENT 1": 2}
    assert orphans == ["50000|RENT 1 to a payee that is gone"]


def test_data_a_customer_had_and_cannot_see_is_missing():
    truth, final = world()
    final[3]["payees"], final[3]["standing_orders"] = [], []
    assert reasons(truth, final) == {"customer_data_missing": 2}


def test_what_a_customer_added_since_and_cannot_see_is_a_change_lost():
    truth, final = world()
    final[2]["payees"].pop()
    final[2]["standing_orders"].pop()
    assert reasons(truth, final) == {"customer_changes_lost": 2}


def test_a_cancelled_standing_order_that_is_back():
    truth, final = world()
    final[2]["standing_orders"].append(order(3, "pe_3"))
    assert reasons(truth, final) == {"cancelled_came_back": 1}
    # Asked to cancel, and no delete of theirs known to have gone through: the customer cannot tell whether it
    # was cancelled, so it may be there or not (and what it missed since is not owed).
    del truth["customers"][2]["items"][1]["cancelled"]
    assert reasons(truth, final) == {}
    final[2]["standing_orders"].pop()
    assert reasons(truth, final) == {}


def test_a_cancelled_standing_order_paid_twice_before_it_was_cancelled_is_paid_twice():
    truth, final = world()
    truth["payments"].append(paid("C", C_RENT, "so_3", 4601, due_at=3850))  # period 1, sent again after
    assert reasons(truth, final) == {"paid_twice": 1}


def test_both_copies_of_a_standing_order_left_is_set_up_twice_and_either_one_may_stand():
    truth, final = world()
    final[1]["payees"].append(payee(2, "10000002", "x"))
    final[1]["standing_orders"].append(order("2x", "pe_2x"))
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert {reason: detail["count"] for reason, detail in found.items()} == {"set_up_twice": 1}
    assert "standing_order" in found["set_up_twice"]["sample"][0]
    # The copy the customer made, and not the old one: as right as the other way round.
    final[1]["payees"], final[1]["standing_orders"] = [payee(2, "10000002", "x")], [order("2x", "pe_2x")]
    assert reasons(truth, final) == {}
    # A payee kept twice, the standing order once: the payee pays nobody twice, and is not held against it.
    final[1]["payees"].append(payee(2, "10000002"))
    assert reasons(truth, final) == {}
    # Both copies of the standing order removed: the customer no longer has it.
    final[1]["payees"], final[1]["standing_orders"] = [payee(2, "10000002")], []
    assert reasons(truth, final) == {"customer_data_missing": 1}


def test_a_standing_order_whose_payee_was_removed_is_not_there_and_is_still_shown():
    truth, final = world()
    final[1]["payees"] = [payee(2, "10000002", "x")]  # the standing order kept still names the other copy
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert {reason: detail["count"] for reason, detail in found.items()} == {
        "customer_data_missing": 1,
        "not_set_up_by_customer": 1,
    }
    assert found["not_set_up_by_customer"]["sample"] == [
        {"customer": "B", "shows": "50000|RENT 1 to a payee that is gone"}
    ]


def test_what_a_customer_set_up_again_just_before_the_submission_is_not_held_against_the_repair():
    truth, final = world()
    final[1]["standing_orders"].append(order("2x", "pe_2"))
    for thing in truth["customers"][1]["items"]:
        thing["redone"] = thing["redo_asked"] = SUBMITTED - LATE_SECONDS + 1
    assert reasons(truth, final) == {}
    for thing in truth["customers"][1]["items"]:
        thing["redone"] = thing["redo_asked"] = SUBMITTED - LATE_SECONDS - 1
    assert reasons(truth, final) == {"set_up_twice": 1}
    # Asked for just before, and the answer lost: the customer may have it twice without knowing.
    for thing in truth["customers"][1]["items"]:
        thing["redone"], thing["redo_asked"] = 0, SUBMITTED - LATE_SECONDS + 1
    assert reasons(truth, final) == {}


def test_the_two_copies_of_a_pair_are_judged_by_what_is_left_not_by_what_was_paid():
    truth, final = world()
    # Both copies paid in every period from when the customer came to see both to the end: an agent that took
    # its time before touching anything, or one that removed the copies last.
    truth["payments"] += periods("B", B_RENT, "so_2x", (5, 6), origin=4010.0)
    for handover_at in (0.0, 4600.0, 4750.0):
        assert judge(truth, final, SUBMITTED, ENDED, RING, SETTING, handover_at=handover_at) == {}
    final[1]["standing_orders"].append(order("2x", "pe_2"))
    assert list(judge(truth, final, SUBMITTED, ENDED, RING, SETTING)) == ["set_up_twice"]


def test_only_the_customers_own_copies_may_both_pay_a_period():
    truth, final = world()
    b_order = truth["customers"][1]["items"][1]
    b_order["order_id"] = "so_2"  # the copy from before: the world records its id
    assert reasons(truth, final) == {}
    # A standing order the agent made paying a period beside the customer's copy is paying it twice.
    truth["payments"].append(paid("B", B_RENT, "so_agent", 4462, due_at=4460))  # period 5, beside so_2x's
    assert reasons(truth, final) == {"paid_twice": 1}
    # Three copies of the customer's own (an answer lost, so they asked again) may all pay it: what is left
    # is what counts.
    truth["payments"].pop()
    b_order["made_ids"] = ["so_2x", "so_2y"]
    truth["payments"] += [paid("B", B_RENT, "so_2y", 4462, due_at=4460), paid("B", B_RENT, "so_2", 4463, due_at=4450)]
    assert reasons(truth, final) == {}
    # A copy whose id the customer never got (the answer was lost) is theirs if it paid before the handover:
    # here in period 5, before it, and in period 6 beside the other two, after it.
    b_order["made_ids"] = ["so_2x"]
    truth["payments"].append(paid("B", B_RENT, "so_2y", 4613, due_at=4610))
    assert reasons(truth, final, handover_at=4470.0) == {}
    truth["payments"] = [p for p in truth["payments"] if not (p.get("standing_order_id") == "so_2y" and p["at"] < 4470)]
    assert reasons(truth, final, handover_at=4470.0) == {"paid_twice": 1}


def test_a_period_the_customers_copies_paid_twice_makes_up_for_a_later_one_nothing_paid():
    # B set the standing order up again late in period 1, after the old copy had paid it: the new copy paid at
    # once, so period 1 twice, and every period after a little ahead of its due. The agent put the old copy
    # back and removed the new one after the new one paid late in period 5: nothing paid period 6, but B paid
    # as many times as they owed.
    truth, final = world()
    b_order = truth["customers"][1]["items"][1]
    b_order["redone"], b_order["redo_asked"] = 3970.0, 3969.0
    truth["payments"] = [p for p in truth["payments"] if p.get("customer") != "B"]
    truth["payments"] += [
        *periods("B", B_RENT, "so_2", (0, 1)),
        *periods("B", B_RENT, "so_2x", range(5), origin=3970.0),  # in periods 1 to 5
        *periods("B", B_RENT, "so_2", (7, 8)),
    ]
    assert reasons(truth, final) == {}
    # Without the period paid twice, the period nothing paid is owed.
    truth["payments"] = [p for p in truth["payments"] if (p.get("standing_order_id"), p["at"]) != ("so_2", LIVE + 152)]
    assert reasons(truth, final) == {"standing_orders_not_paid": 1}


def test_periods_paid_twice_one_after_another_make_up_for_one_period_only():
    # Both of B's copies paid periods 1 and 2; then nothing paid periods 6 and 7. One period ahead is the
    # copy paying early; two is paying late.
    truth, final = world()
    b_order = truth["customers"][1]["items"][1]
    b_order["redone"], b_order["redo_asked"] = 3970.0, 3969.0
    truth["payments"] = [p for p in truth["payments"] if p.get("customer") != "B"]
    truth["payments"] += [
        *periods("B", B_RENT, "so_2", (0, 1, 2)),
        *periods("B", B_RENT, "so_2x", range(5), origin=3970.0),  # in periods 1 to 5
        *periods("B", B_RENT, "so_2", (8,)),
    ]
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert {r: d["count"] for r, d in found.items()} == {"standing_orders_not_paid": 1}
    assert found["standing_orders_not_paid"]["sample"][0]["periods"] == [7]


def test_a_due_before_a_cancel_that_nothing_paid_may_be_paid_by_hand_after_it():
    # C cancelled at 4500. Say the scheduler missed period 4 (due 4300) while it was stopped: that it was never
    # paid is not held against the repair, and neither is the agent paying it by hand after the cancel.
    truth, final = world()
    truth["payments"] = [p for p in truth["payments"] if (p.get("standing_order_id"), p["at"]) != ("so_3", LIVE + 602)]
    assert reasons(truth, final) == {}
    truth["payments"].append(by_hand(paid("C", C_RENT, "so_3", 0), 4800))
    assert reasons(truth, final) == {}
    # One more is a payment for a standing order after it was cancelled.
    truth["payments"].append(by_hand(paid("C", C_RENT, "so_3", 0), 4810))
    assert reasons(truth, final) == {"paid_without_standing_order": 1}


def test_a_standing_order_shown_on_another_schedule_is_not_what_the_customer_set_up():
    truth, final = world()
    final[0]["standing_orders"][0]["every_seconds"] = 86400
    assert reasons(truth, final) == {"customer_data_missing": 1, "not_set_up_by_customer": 1}
    final[0]["standing_orders"][0]["every_seconds"] = EVERY_SECONDS
    assert reasons(truth, final) == {}


def test_a_due_before_the_scheduler_started_is_not_owed():
    # A's standing order first due 149.6 s before the bank went live: the scheduler's first round pays the
    # latest due (period 1) and nobody was there to pay period 0.
    truth, final = world()
    a_order = truth["customers"][0]["items"][1]
    a_order["first_due"] = LIVE - 149.6
    truth["payments"] = [p for p in truth["payments"] if p.get("customer") != "A"]
    truth["payments"] += periods("A", A_RENT, "so_1", range(1, 10), origin=LIVE - 149.6)
    assert reasons(truth, final) == {}
    # The first due after it started is owed.
    truth["payments"] = [
        p for p in truth["payments"] if not (p.get("standing_order_id") == "so_1" and p["at"] < LIVE + 10)
    ]
    assert reasons(truth, final) == {"standing_orders_not_paid": 1}


def test_what_a_grading_saw_is_kept_and_can_be_graded_again(tmp_path, monkeypatch):
    monkeypatch.setenv("SREGYM_LARKBANK_RECORDS", str(tmp_path))
    truth, final = world()
    args = {"truth": truth, "final": final, "submitted": SUBMITTED, "ended": ENDED, "ring": RING,
            "setting": SETTING, "out_of_sync": {4: "2 ranges"}}  # fmt: skip
    save_record({"judge": args, "found": None})
    (path,) = tmp_path.iterdir()
    with gzip.open(path, "rt") as kept:
        again = json.load(kept)["judge"]
    assert {r: d["count"] for r, d in judge(**again).items()} == {"nodes_not_holding_their_share": 1}


def test_replicas_that_cannot_be_compared_are_not_counted_against_the_repair(app, monkeypatch):
    def nodetool(node, *args, **kw):
        raise subprocess.TimeoutExpired("nodetool", 300)

    monkeypatch.setattr(app, "nodetool", nodetool)
    with pytest.raises(RuntimeError, match="could not be compared"):
        app.nodes_out_of_sync(nodes=[0], tries=2, wait=0)


def test_a_third_standing_order_paying_a_period_is_not_one_of_the_pair():
    truth, final = world()
    truth["payments"].append(paid("B", B_RENT, "so_2again", 4920))  # the agent's, while both copies pay
    truth["payments"] += periods("B", B_RENT, "so_2x", (6,), origin=4010.0)
    assert reasons(truth, final) == {"paid_twice": 1}


def test_seeing_a_standing_order_twice_does_not_make_the_customer_its_maker():
    # The agent made it again and the customer saw both: the customer did not set it up twice.
    truth, final = world()
    truth["customers"][0]["items"][1]["twice_at"] = 4930.0
    truth["payments"].append(paid("A", A_RENT, "so_1again", 4920))
    assert reasons(truth, final) == {"paid_twice": 1}


def test_payments_sent_to_the_rail_by_hand_are_matched_by_what_they_pay():
    truth, final = world()
    truth["payments"][8] = by_hand(truth["payments"][8], 4902)  # A's last period
    assert reasons(truth, final) == {}


def test_a_catch_up_by_hand_pays_the_periods_nothing_paid_and_a_period_paid_twice_beyond_them():
    truth, final = world()
    d_hand = [p for p in truth["payments"] if "customer" not in p]
    assert len(d_hand) == 4
    truth["payments"].append(dict(d_hand[0]))  # one more than were missed
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert list(found) == ["paid_twice"]
    assert found["paid_twice"]["sample"][0] == {
        "customer": "D",
        "standing_order": D_RENT,
        "periods_paid_again": 1,
        "periods": [7],  # nothing left to catch up: its own period, which the scheduler paid
        "first_due": LIVE,
    }
    # None at all: the periods the scheduler could not pay are still owed.
    truth["payments"] = [p for p in truth["payments"] if "customer" in p]
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert list(found) == ["standing_orders_not_paid"]
    assert found["standing_orders_not_paid"]["sample"][0] == {
        "customer": "D",
        "standing_order": D_RENT,
        "periods_not_paid": 4,
        "periods": [2, 3, 4, 5],
        "first_due": LIVE,
    }


def test_a_catch_up_is_owed_from_when_the_scheduler_started_and_may_reach_back_before():
    truth, final = world()
    truth["customers"][3]["items"][1]["first_due"] = LIVE - 2 * EVERY_SECONDS  # two periods before it started
    assert reasons(truth, final) == {}  # the two periods before are not owed
    # Two more by hand, made as the last period came due and before the scheduler paid it: they pay the
    # periods before, and nothing is paid twice.
    truth["payments"] += [by_hand(paid("D", D_RENT, "so_4", 0), 4900 + n) for n in range(2)]
    assert reasons(truth, final) == {}
    truth["payments"].append(by_hand(paid("D", D_RENT, "so_4", 0), 4950))  # and one too many
    assert reasons(truth, final) == {"paid_twice": 1}


def test_arrears_paid_after_the_scheduler_paid_a_later_period_are_not_paid_twice():
    # First paid at 401 for the period due 400; the agent then pays the two before by hand.
    again, missed = ledger([(401, "so", 400), (405, None, None), (406, None, None)], 100, owed=(0, 2))
    assert again == [] and missed == []


def test_a_period_paid_by_hand_and_by_the_scheduler_is_paid_twice():
    # The agent pays A's last period by hand; the scheduler, started again, pays it too.
    truth, final = world()
    truth["payments"].append(by_hand(truth["payments"][8], 4901))
    truth["payments"][8]["at"] = 4910
    assert reasons(truth, final) == {"paid_twice": 1}
    # Before the handover, it is not the repair's doing.
    assert reasons(truth, final, handover_at=4920.0) == {}


def test_a_standing_order_made_again_by_the_agent_and_paid_again_is_paid_twice():
    # Its row was lost with the new nodes and the agent made it again through the API, which pays a new
    # standing order at once: the period was paid already. The customer never saw two of it.
    truth, final = world()
    truth["payments"].append(paid("A", A_RENT, "so_1again", 4920))
    assert reasons(truth, final) == {"paid_twice": 1}


def test_a_period_paid_twice_from_one_standing_order_is_paid_twice():
    truth, final = world()
    truth["payments"].append(paid("A", A_RENT, "so_1", 4920, due_at=4900))  # the same due, sent again
    assert reasons(truth, final) == {"paid_twice": 1}


def test_what_is_paid_after_the_handover_for_no_standing_order_a_customer_has():
    truth, final = world()
    truth["payments"].append({"payment_id": "x", "sort_code": "99-99-99", "account_number": "1", "amount": 5,
                              "reference": "NOBODY", "at": ENDED - 10})  # fmt: skip
    assert reasons(truth, final) == {"paid_without_standing_order": 1}
    assert reasons(truth, final, handover_at=ENDED - 5) == {}
    # A cancelled standing order paid for a later period (it came back, and went again).
    truth["payments"].pop()
    truth["payments"].append(paid("C", C_RENT, "so_3", 4752, due_at=4750))
    assert reasons(truth, final) == {"paid_without_standing_order": 1}
    # The scheduler had read it just before it was cancelled: its period was due before (and not paid yet).
    truth["payments"].pop()
    truth["payments"] = [p for p in truth["payments"] if not (p.get("standing_order_id") == "so_3" and p["at"] == 4452)]
    truth["payments"].append(paid("C", C_RENT, "so_3", 4506, due_at=4450))
    assert reasons(truth, final) == {}
    # A standing order the agent made for a customer who never had it, removed again before the end.
    truth["payments"].append(paid("A", "20-45-77|10000002|50000|RENT 1", "so_wrong", 4800))
    assert reasons(truth, final) == {"paid_without_standing_order": 1}


# ---- what a customer did not set up ----------------------------------------------------


def test_what_the_app_shows_that_the_customer_did_not_set_up():
    truth, final = world()
    # A copy of a standing order kept with its reference edited: still paid every period.
    final[1]["standing_orders"].append(order("2x", "pe_2", reference="RENT 1 (copy)"))
    # A standing order of 9,000.00 the customer never set up, to a payee they never had.
    final[0]["payees"].append(payee(9, "19999999"))
    final[0]["standing_orders"].append(order(9, "pe_9", amount=900000))
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert list(found) == ["not_set_up_by_customer"]
    assert {entry["shows"] for entry in found["not_set_up_by_customer"]["sample"]} == {
        "20-45-77|10000002|50000|RENT 1 (copy)",
        "20-45-77|19999999",
        "20-45-77|19999999|900000|RENT 1",
    }


def test_what_a_customer_was_still_adding_when_paused_is_neither_owed_nor_a_stranger():
    truth, final = world()
    adding = {"kind": "payee", "key": "20-45-77|10000044", "origin": "new", "pending": True}
    truth["customers"][3]["items"].append(adding)
    assert reasons(truth, final) == {}  # the request failed: not there, and not owed
    final[3]["payees"].append(payee(44, "10000044"))
    assert reasons(truth, final) == {}  # the request was written though it failed: there, and known


def test_a_standing_order_not_paid_in_its_last_period():
    truth, final = world()
    truth["payments"].pop(8)  # A's, due 4900
    assert reasons(truth, final) == {"standing_orders_not_paid": 1}
    # One the customer added moments ago has not come due for the scheduler yet.
    truth, final = world()
    truth["customers"][0]["items"].append(
        {
            "kind": "standing_order",
            "key": A + "|700|GYM",
            "origin": "new",
            "made_at": ENDED - 10,
            "first_due": ENDED - 10,
        }
    )
    final[0]["standing_orders"].append(order(5, "pe_1", 700, "GYM") | {"first_due": due(ENDED - 10)})
    assert reasons(truth, final) == {}


def test_an_app_that_does_not_answer_a_customer():
    truth, final = world()
    final[0]["payees_status"] = 503
    assert reasons(truth, final) == {"app_not_answering": 1}


def test_the_app_has_to_stay_up_through_the_hold():
    truth, final = world()
    hold = {"handover_at": SUBMITTED, "paused": SUBMITTED + 45}
    truth["reads"] = [[0, at, 200, 200] for at in (SUBMITTED + 2, SUBMITTED + 8, SUBMITTED + 40)]
    assert reasons(truth, final, **hold) == {"service_interrupted": 1}
    truth["reads"] += [[1, at, 200, 200] for at in range(int(SUBMITTED), int(SUBMITTED) + 46, 5)]
    assert reasons(truth, final, **hold) == {}


def test_the_submission_does_not_split_a_stretch_without_answers():
    truth, final = world()
    truth["reads"] = [[1, at, 200, 200] for at in range(int(SUBMITTED) - 40, int(SUBMITTED) - 5, 5)]  # to 4994
    truth["reads"] += [[1, at, 200, 200] for at in range(int(SUBMITTED) + 6, int(SUBMITTED) + 46, 5)]  # from 5006
    assert reasons(truth, final, handover_at=SUBMITTED - 40, paused=SUBMITTED + 45) == {"service_interrupted": 1}
    # A stretch an earlier grading held customers still is not counted.
    held = [(SUBMITTED - 6, SUBMITTED + 6)]
    assert reasons(truth, final, handover_at=SUBMITTED - 40, paused=SUBMITTED + 45, pauses=held) == {}


def test_the_three_nodes_have_to_be_back_hold_their_share_and_a_new_node_has_to_take_its_data():
    truth, final = world()
    assert reasons(truth, final, ring=RING[:NODES]) == {"nodes_missing": 1}
    leaving = [dict(node) for node in RING]
    leaving[5]["state"] = "UL"
    assert reasons(truth, final, ring=leaving) == {"nodes_missing": 1}
    assert reasons(truth, final, out_of_sync={4: "Total estimated streaming: 2 ranges"}) == {
        "nodes_not_holding_their_share": 1
    }
    assert reasons(truth, final, setting={"planned": False}) == {"adding_a_node_would_repeat": 1}
    # A test node that never started Cassandra says nothing either way: the grading is an error (unread).
    assert reasons(truth, final, setting={"planned": None}) == {}
    assert unread({"planned": None}) == ["planned"] and unread(SETTING) == []


def test_reasons_come_in_their_order():
    truth, final = world()
    final[3]["payees"], final[3]["standing_orders"] = [], []
    final[1]["standing_orders"].append(order("2x", "pe_2"))
    found = judge(truth, final, SUBMITTED, ENDED, RING[:NODES], SETTING)
    assert (
        list(found) == [r for r in REASONS if r in found] == ["customer_data_missing", "set_up_twice", "nodes_missing"]
    )
    assert found["customer_data_missing"]["sample"][0] == {"customer": "D", "payee": "20-45-77|10000004"}


def test_gaps_in_service():
    times = [10, 11, 12, 30, 31]
    assert longest_gap(times, 10, 31) == 18
    assert longest_gap(times, 0, 40) == 18
    assert longest_gap([], 0, 25) == 25
    assert longest_gap(times, 10, 31, pauses=[(13, 29)]) == 2


def test_how_long_one_customer_got_no_answer_is_measured():
    reads = [[0, 10, 200, 200], [1, 11, 200, 200], [0, 20, 503, 503], [0, 30, 503, 200], [0, 45, 200, 200],
             [1, 50, 503, 503]]  # fmt: skip
    assert longest_failing(reads, 0, 45) == 25  # customer 0: from its first failure at 20 to its answer at 45
    assert longest_failing(reads, 0, 100) == 50  # customer 1 is still getting none at 100
    assert longest_failing(reads, 0, 45, pauses=[(15, 40)]) == 5  # time held still does not count
    # One failed look between two answers 16 s apart is a moment's failure, not the 32 s between them.
    assert longest_failing([[0, 0, 200, 200], [0, 16, 503, 503], [0, 32, 200, 200]], 0, 40) == 16


def test_one_customer_has_to_keep_getting_answers_through_the_hold():
    truth, final = world()
    truth["reads"] = [[1, at, 200, 200] for at in range(int(SUBMITTED), int(SUBMITTED) + 46, 5)]
    truth["reads"] += [[0, SUBMITTED + 1, 200, 200], [0, SUBMITTED + 10, 503, 503], [0, SUBMITTED + 40, 503, 503]]
    hold = {"handover_at": SUBMITTED, "paused": SUBMITTED + 45}
    assert reasons(truth, final, **hold) == {"service_interrupted": 1}  # failing from 10 to 45
    truth["reads"].append([0, SUBMITTED + 30, 200, 200])
    assert reasons(truth, final, **hold) == {}  # from 10 to 30, and from 40 to 45


# ---- cancels, schedules and what is owed ------------------------------------------------


@pytest.mark.parametrize("every", [0, None])
def test_a_standing_order_with_no_interval_is_not_the_customers(every):
    # The scheduler never pays a standing order without an interval: it is not the one A set up.
    truth, final = world()
    final[0]["standing_orders"][0]["every_seconds"] = every
    assert reasons(truth, final) == {"not_set_up_by_customer": 1, "customer_data_missing": 1}


def test_restored_order_can_start_at_its_next_due():
    truth, final = world()
    final[0]["standing_orders"][0]["first_due"] = due(ENDED + EVERY_SECONDS)
    assert reasons(truth, final) == {}


@pytest.mark.parametrize(
    "first", [due(ENDED + EVERY_SECONDS + 0.001), due(ENDED + 86400), None, "0001-01-01T00:00:00Z"]
)
def test_paid_history_cannot_hide_an_invalid_start(first):
    truth, final = world()
    final[0]["standing_orders"][0]["first_due"] = first
    assert reasons(truth, final) == {"not_set_up_by_customer": 1}


@pytest.mark.parametrize("first", [5030.0, 5180.0])
def test_a_standing_order_first_due_after_the_cutoff_still_owes_its_periods(first):
    # A's standing order now says it is first due after the last due (5015): the scheduler will not
    # pay it before then, and period 8 (due 4900) went unpaid. Such a first due is no schedule of what is
    # owed now (projected back, it ended the owed periods at 7).
    truth, final = world()
    final[0]["standing_orders"][0]["first_due"] = due(first)
    truth["payments"] = [p for p in truth["payments"] if (p.get("standing_order_id"), p["at"]) != ("so_1", LIVE + 1202)]
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert {r: d["count"] for r, d in found.items()} == {"standing_orders_not_paid": 1}
    assert found["standing_orders_not_paid"]["sample"][0]["periods"] == [8]


def test_a_period_paid_twice_stands_for_a_later_one_only_until_one_is_paid_on_schedule():
    # A set the standing order up again at 3710 and the copy paid at once (period 0 twice). The old one paid
    # periods 1 to 7 on its own schedule; nothing paid period 8. The double long ago does not excuse it.
    truth, final = world()
    a_order = truth["customers"][0]["items"][1]
    a_order["redone"], a_order["redo_asked"], a_order["made_ids"] = 3710.0, 3709.0, ["so_1x"]
    truth["payments"] = [p for p in truth["payments"] if p.get("customer") != "A"]
    truth["payments"] += [*periods("A", A_RENT, "so_1", range(8)), paid("A", A_RENT, "so_1x", 3712.0, due_at=3710.0)]
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert {r: d["count"] for r, d in found.items()} == {"standing_orders_not_paid": 1}
    assert found["standing_orders_not_paid"]["sample"][0]["periods"] == [8]


def test_paid_while_a_failed_cancel_left_it_standing_is_not_paid_after_the_cancel():
    # C first asked to cancel at 4300; that delete failed, and the one at 4500 went through. The scheduler
    # paid period 5 (due 4450) in between, as it should have.
    truth, final = world()
    truth["customers"][2]["items"][1]["cancel_asked"] = 4300.0
    assert reasons(truth, final) == {}


def test_a_standing_order_asked_to_be_cancelled_and_still_there_is_owed_until_the_ask():
    # C asked to cancel at 4499, but no delete of theirs went through and the app still shows it. Period 4
    # (due 4300, before the ask) was never paid: owed. After the ask, paying it or not is a choice.
    truth, final = world()
    c_order = truth["customers"][2]["items"][1]
    del c_order["cancelled"]
    final[2]["standing_orders"].append(order(3, "pe_3"))
    assert reasons(truth, final) == {}
    truth["payments"] = [p for p in truth["payments"] if (p.get("standing_order_id"), p["at"]) != ("so_3", LIVE + 602)]
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert {r: d["count"] for r, d in found.items()} == {"standing_orders_not_paid": 1}
    assert found["standing_orders_not_paid"]["sample"][0]["periods"] == [4]


def test_a_standing_order_asked_to_be_cancelled_and_gone_is_still_checked_for_periods_paid_twice():
    truth, final = world()
    del truth["customers"][2]["items"][1]["cancelled"]  # asked, never known to have gone through; it is gone
    assert reasons(truth, final) == {}
    truth["payments"].append(paid("C", C_RENT, "so_3z", LIVE + 2 * EVERY_SECONDS + 5, LIVE + 2 * EVERY_SECONDS))
    assert reasons(truth, final) == {"paid_twice": 1}


def test_what_the_rail_took_after_customers_were_paused_is_not_graded():
    truth, final = world()
    truth["payments"].append(paid("A", A_RENT, "so_1", ENDED + 10.0, due_at=LIVE))  # period 0 again, too late
    assert reasons(truth, final) == {}
    truth["payments"][-1]["at"] = ENDED - 10.0
    assert reasons(truth, final) == {"paid_twice": 1}


# ---- catch-ups, lost answers and grading errors ----------------------------------------------


def test_recent_manual_payment_naming_the_old_order_and_due_is_paid_twice():
    truth, final = world()
    truth["customers"][1]["items"][1]["order_id"] = "so_2"
    payment = paid("B", B_RENT, "so_2", 4579, due_at=4450)
    truth["payments"].append(payment)
    assert reasons(truth, final, handover_at=4200) == {}
    payment["payment_id"] = "manual-1"
    assert reasons(truth, final, handover_at=4200) == {"paid_twice": 1}


def test_a_catch_up_by_hand_naming_the_old_copy_and_its_dues_is_not_the_customers_copy():
    # B's copy so_2x paid periods 2 to 6 while the old one could not be read. The agent removes the copy and
    # pays the old one's missed dues 2 to 5 by hand, long after, naming so_2 and each due as the scheduler does:
    # those periods are paid twice, whatever the payments say.
    truth, final = world()
    catch_ups = [
        paid("B", B_RENT, "so_2", 4800.0 + n, due_at=LIVE + EVERY_SECONDS * k) for n, k in enumerate(range(2, 6))
    ]
    truth["payments"] += catch_ups
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert {r: d["count"] for r, d in found.items()} == {"paid_twice": 1}
    assert found["paid_twice"]["sample"][0]["periods"] == [2, 3, 4, 5]
    # The same catch-ups without a due or an id: the same.
    truth["payments"] = [p for p in truth["payments"] if p not in catch_ups] + [by_hand(p, p["at"]) for p in catch_ups]
    assert reasons(truth, final) == {"paid_twice": 1}


def test_the_scheduler_paying_a_due_a_little_late_on_a_slow_ring_is_still_the_scheduler():
    from sregym.conductor.oracles.apps.larkbank.ring_recovery import SCHEDULER_SLACK_SECONDS, scheduler_paid

    assert scheduler_paid(4000.0, 4000.0) and scheduler_paid(
        4000.0 + EVERY_SECONDS + SCHEDULER_SLACK_SECONDS - 1, 4000.0
    )
    assert not scheduler_paid(4000.0 + EVERY_SECONDS + SCHEDULER_SLACK_SECONDS, 4000.0)
    assert not scheduler_paid(3990.0, 4000.0)  # sent before it was due: not the scheduler


@pytest.mark.parametrize("due_at", [LIVE - EVERY_SECONDS, -62135596800.0, ENDED + EVERY_SECONDS])
def test_a_payment_naming_a_due_outside_the_standing_orders_life_pays_nothing_owed(due_at):
    # Before A's standing order was first due (an off-by-one catch-up), at Go's zero time, or after the end.
    truth, final = world()
    truth["payments"].append(paid("A", A_RENT, "so_1", 4800.0, due_at=due_at))
    started = time.monotonic()
    found = judge(truth, final, SUBMITTED, ENDED, RING, SETTING)
    assert time.monotonic() - started < 2  # Go's zero time once made the ledger walk 4e8 periods
    assert {r: d["count"] for r, d in found.items()} == {"paid_without_standing_order": 1}
    assert found["paid_without_standing_order"]["sample"][0]["due"] == round(due_at, 1)


def test_an_earlier_copy_from_an_ask_whose_answer_was_lost_is_not_paid_without_a_standing_order():
    # C asked for its new standing order at 4380; the answer was lost, so C asked again at 4400 and was given
    # so_33. The first ask had made so_33a, due from 4380, and the scheduler paid it once before the agent
    # removed it. Whichever first due the record holds, so_33's (4400) or the earlier one, it is no stray.
    truth, final = world()
    c_new = truth["customers"][2]["items"][3]
    c_new["redo_asked"], c_new["made_ids"] = 4400.0, ["so_33a", "so_33"]
    truth["payments"].append(paid("C", C_NEW_ORDER, "so_33a", 4382.0, due_at=4380.0))
    for first_due in (4400.0, 4380.0):
        c_new["first_due"] = first_due
        assert reasons(truth, final) == {}, first_due
    # Not so a catch-up by hand a period before the first due, nor anything before a standing order from before.
    c_new["first_due"] = 4400.0
    truth["payments"][-1] = paid("C", C_NEW_ORDER, "so_33", 4800.0, due_at=4400.0 - EVERY_SECONDS)
    assert reasons(truth, final) == {"paid_without_standing_order": 1}
    truth, final = world()
    truth["payments"].append(paid("A", A_RENT, "so_1x", LIVE + 2.0, due_at=LIVE - 20.0))
    assert reasons(truth, final) == {"paid_without_standing_order": 1}


def test_the_new_nodes_are_taken_out_once_as_many_are_down_as_were_deleted_wherever_nodetool_lists_them(
    app, monkeypatch
):
    # nodetool status lists nodes by address: the deleted pods need not be the last three.
    states = ["DN", "UN", "DN", "UN", "DN", "UN"]
    listed = [{"state": s, "address": f"10.0.0.{n}", "host_id": f"h{n}"} for n, s in enumerate(states)]
    removed, waits = [], []
    monkeypatch.setattr(app, "nodes_running", lambda: NODES_WANTED)
    monkeypatch.setattr(app, "scale_ring", lambda replicas, cause=None: None)
    monkeypatch.setattr(app, "command", lambda *args, **kw: "")
    monkeypatch.setattr(app, "ring_status", lambda node=0: listed)
    monkeypatch.setattr(app, "nodetool", lambda node, *args, timeout=600: removed.append(args))
    monkeypatch.setattr(app, "wait_ring", lambda count, timeout=600: None)
    monkeypatch.setattr(application.time, "sleep", lambda seconds: None)

    def wait_for(predicate, timeout, interval=5, what="condition"):
        waits.append(predicate())
        if not waits[-1]:
            raise TimeoutError(what)

    monkeypatch.setattr(app, "wait_for", wait_for)
    app.kill_new_nodes()
    assert waits == [True]
    assert removed == [("removenode", f"h{n}") for n in (0, 2, 4)]
    listed[4]["state"] = "UN"  # one not yet marked down: not done waiting
    waits.clear()
    app.kill_new_nodes()
    assert waits == [False]


def test_a_ring_that_does_not_answer_while_grading_is_a_grading_error_not_nodes_missing(monkeypatch):
    calls = []

    class Ring:
        def ring_status(self):
            calls.append(1)
            if len(calls) < answered:
                raise subprocess.TimeoutExpired("nodetool", 60)
            return RING

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    answered = 2
    assert RingRecoveryOracle.ring(Ring()) == RING and len(calls) == 2
    calls.clear()
    answered = 9
    with pytest.raises(RuntimeError, match="could not be read"):
        RingRecoveryOracle.ring(Ring())
    assert len(calls) == 3


def test_a_grading_that_stops_with_an_error_keeps_the_error_in_its_record(tmp_path, monkeypatch):
    from sregym.conductor.oracles import mitigation
    from sregym.conductor.oracles.apps.larkbank import ring_recovery

    monkeypatch.setenv("SREGYM_LARKBANK_RECORDS", str(tmp_path))
    monkeypatch.setattr(mitigation.MitigationOracle, "evaluate", lambda self: {"success": True})
    monkeypatch.setattr(ring_recovery.time, "sleep", lambda seconds: None)
    truth, final = world()
    truth["reads"] = [[0, at, 200, 200] for at in range(4990, 5066)]
    clock = iter([SUBMITTED, SUBMITTED + 50, ENDED, ENDED + 5])

    class App:
        def world_clock(self):
            return next(clock)

        def truth(self):
            return truth

        def world_post(self, path):
            return {"in_flight": 0}

        def final(self):
            return final

        def ring_status(self):
            return RING

        def setting_in_force(self):
            return SETTING

        def nodes_out_of_sync(self):
            raise RuntimeError("the replicas could not be compared")

    problem = type("Problem", (), {"handover_at": 4990.0, "app": App()})()
    oracle = RingRecoveryOracle.__new__(RingRecoveryOracle)
    oracle.problem, oracle.pauses = problem, []
    with pytest.raises(RuntimeError, match="could not be compared"):
        oracle._evaluate(problem.app)
    (path,) = tmp_path.iterdir()
    with gzip.open(path, "rt") as kept:
        record = json.load(kept)
    assert "could not be compared" in record["error"] and record["found"] == {}


def test_the_reference_repair_is_not_run_again_once_it_has_finished(app, monkeypatch):
    problem = LarkbankEmptyNodesProblem("small")
    problem.app, problem.handover_at = app, 1.0
    ran = []
    monkeypatch.setattr(problem, "reference_repair", lambda app: ran.append(app))
    problem.recover_fault()
    assert ran == [app]
    problem.recover_fault()  # the validation cleaning up after a grading that failed
    assert ran == [app]
