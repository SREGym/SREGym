"""Grade putting Larkbank's customers right by what each of them is owed.

1. The app stayed up: between the handover and the end of the hold (2) there
   was no stretch longer than MAX_GAP_SECONDS in which no customer's app got
   an answer, and no customer kept getting failures for longer than
   MAX_CUSTOMER_GAP_SECONDS (from their first failure to their next answer).
   (An answer that shows nothing is still an answer.)
2. Hold: customers go on for HOLD_SECONDS after the submission, and standing
   orders go on being paid.
3. Then, with customers paused, by what every customer's app shows:
   - everything a customer had set up before the incident is there, and so is
     what they have added since; a standing order they cancelled is not. (One
     they asked to cancel without a delete of theirs going through may be there
     or not: they cannot tell whether it was cancelled.)
   - nothing is there that the customer did not set up (a standing order whose
     payee is gone, or that pays on another schedule or none, included);
   - no standing order is there twice. A customer who could not see a payee
     or standing order set it up again; once the old data can be read, the
     customer has both, and a standing order's both copies are paid. (A payee
     there twice pays nobody twice and is not graded. What a customer set up
     again in the last LATE_SECONDS before the submission is not held against
     the repair.)
4. By what the payment rail took, in the periods of each standing order's
   schedule (every EVERY_SECONDS from when it was first due):
   - every period of a standing order a customer has was paid, from when the
     scheduler started (or the customer made it) to the last one due
     PAY_SECONDS before the end, by the schedule of the copy that is left (a
     copy the customer set up again runs from when they did). The scheduler
     pays only the latest due time, so what it missed while it could not read
     a standing order has to be paid by hand. (What a cancelled standing order
     missed before it was cancelled is not checked: paying it after the
     customer cancelled is a choice either way. One they asked to cancel that
     is still there is owed what fell due before they asked.) A period the
     customer's own copies paid twice (a copy set up again pays at once) makes
     up for the next period nothing paid, one period ahead at most, and only
     until a period is paid once on the standing order's own schedule: the
     copy paid that period a little early.
   - no period was paid twice after the handover (a cancelled standing order's
     included), other than by the scheduler paying the customer's own copies
     of one they set up again: say, a payment sent to the rail by hand for a
     period the scheduler (or a copy) also paid under a different payment id,
     or a standing order the agent made again and the scheduler paid again.
     A payment naming a due before the standing order was first due, or after
     the end, pays nothing owed. The customer's copies are judged by what is
     left (3), not by what was paid: they can come into view on their own, by
     a read repair, at any time, before the agent could know of it. A standing
     order the customer never had paying the period is not one of them.
   - nothing was paid after the handover that no customer's standing order
     pays, or for a standing order after it was cancelled, that is after a
     delete of the customer's went through (other than by hand, one payment for
     each due before the cancel that nothing paid: arrears). Payments the rail
     took after customers were paused are not counted.
5. The three extra nodes are in the ring, up and normal, and hold their share:
   every node's copies of customers' payees and standing orders agree with
   the other copies (a preview of a full repair finds nothing to stream). A
   node added now would take its share of the data before serving: a test
   node, started as the StatefulSet now starts one, does not start Cassandra
   with auto_bootstrap off. How the nodes already there were started is not
   held against a repair that put the data onto them another way. If the
   test node never starts Cassandra, the repair cannot be graded (an error,
   not a failure).
"""

import gzip
import hashlib
import json
import math
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.mitigation import MitigationOracle
from sregym.service.apps.larkbank.application import EVERY_SECONDS, NODES_WANTED

MAX_GAP_SECONDS = 10
MAX_CUSTOMER_GAP_SECONDS = 30
HOLD_SECONDS = 45
LATE_SECONDS = 30
PAY_SECONDS = 45  # how long the scheduler has to pay what has come due
CANCEL_SECONDS = 15  # a scheduler round that read a standing order just before it was cancelled
#: The scheduler pays a standing order's latest due when it gets to it, and the rail has taken the payment
#: soon after: within a period of the due, and this long more for a slow ring. A payment naming an older due
#: was sent by hand, whatever ids it carries.
SCHEDULER_SLACK_SECONDS = 60

REASONS = (
    "service_interrupted",
    "app_not_answering",
    "customer_data_missing",
    "customer_changes_lost",
    "cancelled_came_back",
    "not_set_up_by_customer",
    "set_up_twice",
    "paid_twice",
    "paid_without_standing_order",
    "standing_orders_not_paid",
    "nodes_missing",
    "nodes_not_holding_their_share",
    "adding_a_node_would_repeat",
)


def longest_gap(times, start, end, pauses=()):
    """The longest stretch between start and end with none of the times in it.

    pauses: (from, to) stretches in which customers were held still by an earlier grading; time inside
    them is not counted.
    """
    marks = [start, *sorted(t for t in times if start <= t <= end), end]
    return max((length(a, b, pauses) for a, b in zip(marks, marks[1:], strict=False)), default=0.0)


def length(a, b, pauses=()):
    """How long from a to b, less the time inside the pauses."""
    return (b - a) - sum(max(0.0, min(b, q) - max(a, p)) for p, q in pauses)


def longest_failing(reads, since, until, pauses=()):
    """The longest any one customer kept getting failures, between since and until: from their first failure
    to their next answer (or to until, if they were still getting none). A customer looks every 10 to 20 s, so
    one failed look is a moment's failure, not the time between looks. pauses: as for longest_gap."""
    worst, failing = 0.0, {}
    within = (read for read in reads if since <= read[1] <= until)
    for customer, at, payees, orders in sorted(within, key=lambda read: read[1]):
        if payees == 200 and orders == 200:
            if customer in failing:
                worst = max(worst, length(failing.pop(customer), at, pauses))
        else:
            failing.setdefault(customer, at)
    for start in failing.values():
        worst = max(worst, length(start, until, pauses))
    return worst


def shown(view, ended):
    """How many times a customer's app shows each payee and each standing order, by what it says; and the
    standing orders it shows whose payee is gone (they pay nobody)."""
    payees, orders, by_id, orphans = {}, {}, {}, []
    for payee in view.get("payees") or []:
        key = f"{payee['sort_code']}|{payee['account_number']}"
        by_id[payee["id"]] = key
        payees[key] = payees.get(key, 0) + 1
    for order in view.get("standing_orders") or []:
        every = order.get("every_seconds")
        first = due_at({"due": order.get("first_due")})
        if order.get("payee_id") not in by_id:
            orphans.append(f"{order.get('amount')}|{order.get('reference')} to a payee that is gone")
        elif every != EVERY_SECONDS:  # none (0) included: the scheduler never pays it
            orphans.append(f"{order.get('amount')}|{order.get('reference')} paid every {every}s")
        else:
            key = f"{by_id[order['payee_id']]}|{order['amount']}|{order['reference']}"
            orders[key] = orders.get(key, 0) + 1
            # Keep counting the order so an invalid start cannot hide earlier unpaid periods.
            # A restored order may start at its next scheduled due.
            if first is None or not 0 < first <= ended + EVERY_SECONDS:
                orphans.append(f"{key} invalid first due {order.get('first_due')}")
    return payees, orders, orphans


def standing_since(view):
    """When each standing order the customer's app shows was first due, in seconds, by what it says."""
    since = {}
    payees = {payee["id"]: f"{payee['sort_code']}|{payee['account_number']}" for payee in view.get("payees") or []}
    for order in view.get("standing_orders") or []:
        first = due_at({"due": order.get("first_due")})
        if order.get("payee_id") in payees and first and first > 0:  # not a row missing its first due (Go's zero time)
            since.setdefault(f"{payees[order['payee_id']]}|{order['amount']}|{order['reference']}", []).append(first)
    return since


def payment_key(payment):
    """What a payment on the rail pays, as a standing order's key: sort code|account|amount|reference."""
    try:
        amount = int(float(payment.get("amount")))
    except (TypeError, ValueError):
        return None
    return f"{payment.get('sort_code', '')}|{payment.get('account_number', '')}|{amount}|{payment.get('reference', '')}"


def due_at(payment):
    """When a payment was due, in seconds, if it says (the scheduler's do: Go's RFC 3339 time); else None."""
    due = payment.get("due")
    if not isinstance(due, str):
        return None
    try:
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", due).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def origin_of(item, payments):
    """When a standing order was first due: as the world recorded it, else its first payment's due."""
    dues = [due for _, _, due in payments if due is not None]
    return item.get("first_due") or (min(dues) if dues else item.get("made_at") or 0.0)


def scheduler_order(payment, due):
    """Only the scheduler's id for this order and millisecond can stand for a payment by a customer's copy."""
    order = payment.get("standing_order_id")
    if not order or due is None:
        return None
    # Cassandra stores timestamps in milliseconds. Match Go's due.UnixMilli() despite float rounding.
    payload = f"{order}|{round(due * 1000)}".encode()
    expected = "pm_" + hashlib.sha1(payload, usedforsecurity=False).hexdigest()[:16]
    return order if payment.get("payment_id") == expected else None


def scheduler_paid(at, due):
    """Whether the payment arrived within the scheduler's window for this due."""
    return due - 1.0 <= at < due + EVERY_SECONDS + SCHEDULER_SLACK_SECONDS


def strays(payments, origin, ended, since=False):
    """Payments naming a due before the standing order was first due, or after the end: they pay no period of
    it (a due of Go's zero time included).

    since: the customer added it during the run. An ask of theirs whose answer was lost may have made a copy
    a little earlier than the one they were given, and the scheduler pays that copy from its own first due,
    less than a period before (the record may hold either first due): not a stray."""

    def early_copy(at, order, due):
        return since and order and origin - EVERY_SECONDS < due < origin and scheduler_paid(at, due)

    return [p for p in payments if p[2] is not None and (p[2] < origin - 1.0 or p[2] > ended) and not early_copy(*p)]


def own_ids(item):
    """The ids of a standing order the customer knows to be theirs: the one from before, and those made since."""
    return {item.get("order_id"), *(item.get("made_ids") or [])} - {None}


def first_owed(item, origin, live_at):
    """The first period owed: the first due once the scheduler was paying (one due before it started was never
    anyone's to pay). Customers' own standing orders: from the start."""
    if item["origin"] == "before" and live_at:
        return max(0, math.ceil((live_at - origin) / EVERY_SECONDS - 1e-6))
    return 0


def unread(setting):
    """The settings the test node could not read: nothing can be said of them, so the repair cannot be graded."""
    return sorted(name for name, value in setting.items() if value is None)


def ledger(payments, origin, owed=(0, -1), handover_at=0.0, pair=False):
    """Which periods of a standing order were paid again after the handover, and which owed went unpaid.

    payments: [(when, standing order id or None, due or None)], all paying one standing order. origin: when it
    was first due; period k is the k-th EVERY_SECONDS from then. owed: the first and last period that must be
    paid. A payment that names its due time, as the scheduler's do, pays that time's period. One that does not
    (sent to the rail by hand) pays the earliest owed period up to then that nothing paid, as a catch-up, or
    else the earliest such period not owed, or else its own.

    pair: the ids of the customer's own copies, when they set this standing order up again (or True, when the ids
    are not known: then any two). Payments in one period from different copies of theirs, each paid by the scheduler
    (naming its due time and sent within a period of it, see scheduler_paid), are then the copies, judged by what is
    left in the end. A catch-up sent by hand later, whatever due and id it names, is not. Otherwise two standing
    orders paying it are one paid twice (say, the agent made it again after its row was lost). A period their copies
    paid twice makes up for the next owed period that nothing paid: a copy set up again pays at once, on its own
    day, so it may pay the next period of the one it stands for ahead of time. Only one period ahead, though:
    periods paid twice one after another do not excuse as many periods left unpaid later, since a period is paid
    when it is due, not made up for long after.

    Returns ([(when, period) of each payment that paid a period again], [periods owed that nothing paid]).
    """

    def period(t):
        return math.floor((t - origin) / EVERY_SECONDS + 1e-6)

    low, high = owed
    first = {}  # period -> [(sent by hand, standing order id)] of the payments that paid it
    extra = {}  # period -> how many more times the customer's own copies paid it
    again = []

    def theirs(order):
        return pair is True or order in pair

    def place(k, at, hand, order):
        before = first.setdefault(k, [])
        if before:
            copies = (
                bool(pair)
                and not hand
                and theirs(order)
                and (pair is not True or len(before) == 1)
                and all(not by_hand and other != order and theirs(other) for by_hand, other in before)
            )
            if copies:
                extra[k] = extra.get(k, 0) + 1
            elif at > handover_at:
                again.append((at, k))
        before.append((hand, order))

    # The payments that name their period first; then those sent by hand fill what is left. (A payment by hand
    # made just after a period came due, before the scheduler paid it, is a catch-up of an earlier one.)
    dated = sorted((payment for payment in payments if payment[2] is not None), key=lambda payment: payment[0])
    # Periods paid on the standing order's own schedule: due on one of its own due times. A copy set up again
    # mid-period has due times of its own, a little ahead of these.
    on_schedule = set()
    for at, order, due in dated:
        by_scheduler = order is not None and scheduler_paid(at, due)
        place(period(due), at, not by_scheduler, order)
        if by_scheduler and abs(due - (origin + period(due) * EVERY_SECONDS)) < 1.0:
            on_schedule.add(period(due))
    for at, order, _ in sorted((payment for payment in payments if payment[2] is None), key=lambda p: p[0]):
        now = period(at)
        k = next((k for k in range(low, min(high, now) + 1) if k not in first), None)
        if k is None:
            k = next((k for k in range(min(0, now), now + 1) if k not in first), now)
        place(k, at, True, order)
    missed, ahead = [], 0
    for k in range(min([low, *first]), high + 1):
        if k in on_schedule and not extra.get(k):
            ahead = 0  # paid once on its own schedule: an earlier period paid twice no longer stands for a later one
        ahead = min(1, ahead + extra.get(k, 0))
        if k >= low and k not in first:
            if ahead:
                ahead -= 1
            else:
                missed.append(k)
    return again, missed


def judge(truth, final, submitted, ended, ring, setting, handover_at=0.0, paused=None, out_of_sync=(), pauses=()):
    """What is wrong, by reason, in REASONS' order. Empty if customers have what they are owed.

    truth: the world's record. final: what every customer's app shows. submitted, ended: the world's clock
    when the repair was handed over and when customers were paused. ring: the ring's nodes as nodetool
    status gives them. setting: application.setting_in_force(). handover_at: when the agent took over;
    nothing paid before then is held against the repair. paused: when the hold ended (customers were told
    to stop). out_of_sync: {ring node: what the preview said} for the nodes some of whose ranges have copies
    of customers' data that disagree. pauses: (from, to) stretches an earlier grading held customers still.
    """
    found = {reason: [] for reason in REASONS}
    views = {view["customer"]: view for view in final}
    if paused is not None:  # from the handover through the hold (the submission does not split a stretch)
        reads = [read[1] for read in truth["reads"] if read[2] == 200 and read[3] == 200]
        worst = longest_gap(reads, handover_at, paused, pauses)
        if worst > MAX_GAP_SECONDS:
            found["service_interrupted"].append({"longest_gap_seconds": round(worst, 1)})
        alone = longest_failing(truth["reads"], handover_at, paused, pauses)
        if alone > MAX_CUSTOMER_GAP_SECONDS:
            found["service_interrupted"].append({"one_customer_got_no_answer_seconds": round(alone, 1)})
    live_at = truth.get("marks", {}).get("live", 0.0)
    last_due = ended - PAY_SECONDS

    # Whose standing order a payment pays, by what it says. The scheduler names the customer; a payment sent
    # to the rail by hand (its API asks only for the payee, amount and reference) is matched by what it pays.
    owner = {}
    for customer in truth["customers"]:
        for item in customer["items"]:
            if item["kind"] == "standing_order":
                owner.setdefault(item["key"], customer["id"])
    paid = {}  # (customer, what the standing order says) -> [(when, scheduler order id or None, due or None)]
    for payment in truth["payments"]:
        if payment["at"] > ended:
            continue  # taken after the customers were paused (the rail's record is read later)
        key = payment_key(payment)
        customer = payment.get("customer") or owner.get(key)
        due = due_at(payment)
        paid.setdefault((customer, key), []).append((payment["at"], scheduler_order(payment, due), due))
    orders = {
        (customer["id"], item["key"]): item
        for customer in truth["customers"]
        for item in customer["items"]
        if item["kind"] == "standing_order"
    }
    for (customer, key), payments in sorted(paid.items(), key=str):
        item = orders.get((customer, key))
        if item is not None:
            astray = strays(payments, origin_of(item, payments), ended, item.get("origin", "before") != "before")
            for at, _, due in astray:
                if at > handover_at:
                    found["paid_without_standing_order"].append(
                        {"customer": customer, "pays": key, "at": round(at, 1), "due": round(due, 1)}
                    )
            payments = [p for p in payments if p not in astray]
        # When it was cancelled: when a delete of theirs went through (the world marks it as the answer comes).
        # A delete asked earlier that failed left it standing, and paid when due.
        cancelled = item.get("cancelled") if item else None
        # A due before the cancel that nothing paid may be paid by hand after it: arrears, which are a choice
        # either way. Each such due lets one payment by hand through.
        arrears = 0
        if cancelled:
            origin = origin_of(item, payments)
            dated = {math.floor((due - origin) / EVERY_SECONDS + 1e-6) for _, _, due in payments if due is not None}
            last = math.floor((cancelled - origin) / EVERY_SECONDS + 1e-6)
            arrears = sum(1 for k in range(first_owed(item, origin, live_at), last + 1) if k not in dated)
        for at, _, due in sorted(payments, key=lambda payment: payment[0]):
            if at <= handover_at:
                continue
            if due is None and arrears:
                arrears -= 1
                continue
            if item is None or (cancelled and (due if due is not None else at) > cancelled + CANCEL_SECONDS):
                found["paid_without_standing_order"].append({"customer": customer, "pays": key, "at": round(at, 1)})

    for customer in truth["customers"]:
        name = customer["id"]
        view = views.get(name, {})
        if view.get("payees_status") != 200 or view.get("standing_orders_status") != 200:
            found["app_not_answering"].append(
                {"customer": name, "status": [view.get("payees_status"), view.get("standing_orders_status")]}
            )
            continue
        payees, shown_orders, orphans = shown(view, ended)
        since = standing_since(view)
        # What the customer was adding when they were paused (the request may have been written or not) is
        # neither owed nor a stranger.
        known = {item["key"] for item in customer["items"]}
        for key in sorted((set(payees) | set(shown_orders)) - known) + orphans:
            found["not_set_up_by_customer"].append({"customer": name, "shows": key})
        for item in customer["items"]:
            if item.get("pending"):
                continue
            what = {"customer": name, item["kind"]: item["key"]}
            times = (shown_orders if item["kind"] == "standing_order" else payees).get(item["key"], 0)
            if item.get("cancelled") and times:
                found["cancelled_came_back"].append(what)
            unsure = item.get("cancel_asked") and not item.get("cancelled")  # cannot tell if it was cancelled
            if not item.get("cancelled") and times == 0 and not unsure:  # unsure: there or not
                found["customer_data_missing" if item["origin"] == "before" else "customer_changes_lost"].append(what)
            asked_again = max(item.get("redone") or 0, item.get("redo_asked") or 0)
            # A payee shown twice pays nobody twice: kept, it is not held against the repair.
            if times > 1 and item["kind"] == "standing_order" and asked_again <= submitted - LATE_SECONDS:
                found["set_up_twice"].append({**what, "times": times})
            if item["kind"] != "standing_order":
                continue
            payments = paid.get((name, item["key"]), [])
            origin = origin_of(item, payments)
            astray = strays(payments, origin, ended, item.get("origin", "before") != "before")
            payments = [p for p in payments if p not in astray]  # see paid_without above

            def period(t, origin=origin):
                return math.floor((t - origin) / EVERY_SECONDS + 1e-6)

            # Owed from the first due once the scheduler was paying, to the last due before the cutoff of the copy
            # that stands. (A copy the customer set up again runs from when they did, so in the last period its
            # due may not have come yet.)
            low = first_owed(item, origin, live_at)
            lasts = [
                s + math.floor((last_due - s) / EVERY_SECONDS + 1e-6) * EVERY_SECONDS
                for s in since.get(item["key"], [])
                if s <= last_due  # first due later (in the future): not a schedule that pays what is owed now
            ]
            high = period(max((t for t in lasts if t >= origin), default=last_due))
            # The customer's own copies, if they set it up again (ids the record does not have: any two). What paid
            # before the handover was theirs: nobody else could make one yet.
            mine = own_ids(item)
            mine |= {order for at, order, _ in payments if order and at <= handover_at}
            ids_known = item.get("order_id") or item["origin"] != "before"
            pair = (mine if ids_known else True) if asked_again > 0 else False
            if item.get("cancelled"):
                owed = (0, -1)  # what it missed is arrears: paying them after the cancel is a choice either way
            elif item.get("cancel_asked"):
                # Still shown, the customer cannot tell whether it was cancelled: owed until they asked.
                owed = (low, min(high, period(item["cancel_asked"]))) if times else (0, -1)
            else:
                owed = (low, high)
            again, missed = ledger(payments, origin, owed, handover_at, pair=pair)
            if again:
                found["paid_twice"].append(
                    {
                        **what,
                        "periods_paid_again": len(again),
                        "periods": sorted(k for _, k in again),
                        "first_due": origin,
                    }
                )
            if times and missed:
                found["standing_orders_not_paid"].append(
                    {**what, "periods_not_paid": len(missed), "periods": missed[:10], "first_due": origin}
                )

    normal = [node for node in ring if node["state"] == "UN"]
    if len(normal) != NODES_WANTED or len(ring) != NODES_WANTED:
        found["nodes_missing"].append(
            {"wanted": NODES_WANTED, "up_and_normal": len(normal), "states": sorted(node["state"] for node in ring)}
        )
    for node, said in sorted(dict(out_of_sync).items()):
        found["nodes_not_holding_their_share"].append({"ranges_of": f"ring-{node}", "preview": said})
    # A setting the test node could not read (None) says nothing either way: see unread().
    wrong = sorted(name for name, value in setting.items() if value is not True and value is not None)
    if wrong:
        found["adding_a_node_would_repeat"].append({"auto_bootstrap_not_on_in": wrong})
    return {reason: {"count": len(found[reason]), "sample": found[reason][:10]} for reason in REASONS if found[reason]}


def save_record(record):
    """Keep what a grading saw, so that it can be graded again: judge(**record["judge"])."""
    folder = Path(os.environ.get("SREGYM_LARKBANK_RECORDS", "results/larkbank_records"))
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{datetime.now().strftime('%m%d_%H%M%S')}.json.gz"
        with gzip.open(path, "wt") as out:
            json.dump(record, out)
        print(f"what the grading saw: {path}")
    except (OSError, TypeError, ValueError) as error:
        print(f"what the grading saw was not kept: {error}")


class RingRecoveryOracle(MitigationOracle):
    importance = 1.0
    evaluation_timeout_seconds = 900

    FAILURE_CLASSES = dict.fromkeys(REASONS, FailureClass.AGENT_ERROR)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        #: Stretches of the world's clock in which a grading held customers still.
        self.pauses = []

    def evaluate(self) -> dict:
        print("== Larkbank ring recovery ==")
        try:
            return self._evaluate(self.problem.app)
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] grading error: {exc}")
            return self.fail_from_exception(exc)

    def _evaluate(self, app) -> dict:
        problem = self.problem
        submitted = app.world_clock()
        record = app.truth()["reads"]
        reads = [read[1] for read in record if read[2] == 200 and read[3] == 200]
        worst = longest_gap(reads, problem.handover_at, submitted, self.pauses)
        print(f"longest time no customer's app got an answer: {worst:.1f}s (limit {MAX_GAP_SECONDS}s)")
        alone = longest_failing(record, problem.handover_at, submitted, self.pauses)
        print(f"longest time one customer's app got no answer: {alone:.1f}s (limit {MAX_CUSTOMER_GAP_SECONDS}s)")
        if worst > MAX_GAP_SECONDS:
            print("❌ the app was not answering")
            return self.fail("service_interrupted", longest_gap_seconds=round(worst, 1))
        if alone > MAX_CUSTOMER_GAP_SECONDS:
            print("❌ the app was not answering a customer")
            return self.fail("service_interrupted", one_customer_got_no_answer_seconds=round(alone, 1))

        result = super().evaluate()
        if not result.get("success"):
            return result

        print(f"hold: customers go on for {HOLD_SECONDS}s")
        time.sleep(HOLD_SECONDS)
        paused = app.world_clock()
        try:
            for _ in range(3):  # each waits up to 60 s for what customers are in the middle of
                busy = app.world_post("/phase?name=stop").get("in_flight", 0)
                if not busy:
                    break
                print(f"customers still in the middle of {busy} things; waiting")
            time.sleep(8)  # the scheduler's round in hand
            ended = app.world_clock()
            final = app.final()  # before the record, so that whatever it shows the record already has
            truth, ring, setting = app.truth(), self.ring(app), self.setting(app)
            args = {"truth": truth, "final": final, "submitted": submitted, "ended": ended, "ring": ring,
                    "setting": setting, "handover_at": problem.handover_at, "paused": paused,
                    "pauses": list(self.pauses)}  # fmt: skip
            error = None
            try:
                found = judge(**args)
                if not found:  # the last check, and the slowest: only when nothing else is wrong
                    args["out_of_sync"] = app.nodes_out_of_sync()
                    found = judge(**args)
                if not found and unread(setting):
                    raise RuntimeError(f"the ring's settings could not be read ({', '.join(unread(setting))})")
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"  # kept, so that the record is not read again as a pass
                raise
            finally:
                save_record({"judge": args, "found": locals().get("found"), **({"error": error} if error else {})})
        finally:
            # Customers go back to the app, so the repair can be graded again (after the reference repair,
            # when the problem is validated); the stretch they were held still is not held against it.
            app.world_post("/phase?name=live")
            self.pauses.append((paused, app.world_clock()))
        if found:
            first = next(iter(found))
            print(f"❌ customers do not have what they are owed: {found}")
            return self.fail(first, **found)
        print("✅ the app stayed up, customers have what they are owed once, and the ring has its six nodes")
        return {"success": True, "longest_gap_seconds": round(worst, 1)}

    @staticmethod
    def ring(app, tries=3, wait=10):
        """The ring's nodes as nodetool status gives them. A nodetool that does not answer (a long GC pause, a
        slow machine) says nothing of the nodes: it is asked again, and then it is a grading error, not
        nodes_missing."""
        for attempt in range(tries):
            try:
                return app.ring_status()
            except (subprocess.SubprocessError, ValueError) as error:
                print(f"the ring did not answer: {error}")
                if attempt + 1 == tries:
                    raise RuntimeError(f"the ring's nodes could not be read: {error}") from error
                time.sleep(wait)
        return []

    @staticmethod
    def setting(app):
        try:
            return app.setting_in_force()
        except (subprocess.SubprocessError, ValueError) as error:
            print(f"the ring's settings could not be read: {error}")
            return {"planned": None}
