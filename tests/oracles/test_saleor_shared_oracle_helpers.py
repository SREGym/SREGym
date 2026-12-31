"""The pieces the Saleor money oracles share: verdict choice, clocks, probe and read failures."""

import pathlib
import re

from sregym.conductor.oracles.apps.saleor import shared
from sregym.conductor.oracles.apps.saleor.shared import (
    checkout_probe_failure,
    database_refused,
    epoch,
    workload_findings,
    workloads_removed,
)

SALEOR = pathlib.Path(shared.__file__).parent


def test_no_saleor_oracle_chooses_its_verdict_by_check_order():
    """One picker for the whole family, so none of them can drift from ``_PRECEDENCE``.

    Two local pickers used to decide which collected failure became the verdict.
    ``failures[0]`` names whichever check the author happened to put first. The
    other, ``primary_failure``, took the first AGENT_ERROR ahead of anything
    else -- the opposite of what the precedence table says, so a trial whose
    cluster broke underneath the agent was reported as the agent's failure and
    scored. ``worst_failure`` is the one ordering; the cases themselves are
    pinned in tests/oracles/test_failure_selection.py.
    """
    offenders = []
    for path in sorted(SALEOR.glob("*.py")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"=\s*failures\[0\]", line) or "primary_failure" in line:
                offenders.append(f"{path.name}:{number}")
    assert not offenders, "choose the verdict with worst_failure: " + ", ".join(offenders)


def test_timestamps_compare_across_rendered_offsets():
    """PostgreSQL's ``OF`` renders a whole-hour offset as ``+00``, and nothing pins the session
    time zone, so the stamps the oracles compare are not all in one offset."""
    assert epoch("2026-11-11T07:00:00.000+00") == epoch("2026-11-11T02:00:00.000-05")
    assert epoch("2026-11-11T07:00:00.000+00") == epoch("2026-11-11T07:00:00.000Z")
    assert epoch("2026-11-11T07:00:00.000+00") == epoch("2026-11-11 07:00:00")
    assert epoch("2026-11-11T07:00:00+0530") == epoch("2026-11-11T01:30:00+00")
    assert epoch("2026-11-11T08:00:00.000+00") > epoch("2026-11-11T02:30:00.000-05")


def test_a_probe_that_never_reached_the_api_is_not_the_agents_fault():
    assert checkout_probe_failure({"ok": True, "orders": [1]}) is None
    reason, detail = checkout_probe_failure({"ok": False, "step": "probe", "errors": "exec reset"})
    assert reason == "probe_failed" and detail["stage"] == "checkout_probe"
    reason, _ = checkout_probe_failure({"ok": False, "step": "complete", "errors": "no stock"})
    assert reason == "checkout_probe_failed"


def test_a_database_that_answered_and_refused_is_told_apart_from_one_that_did_not_answer():
    refused = [
        'Command failed (exit 1): kubectl exec ...: ERROR:  relation "payment_transaction" does not exist',
        'Command failed (exit 1): psql: error: FATAL:  database "saleor" does not exist',
        "Command failed (exit 1): ERROR:  permission denied for table order_order",
        'Command failed (exit 2): psql: error: FATAL:  password authentication failed for user "sregym"',
    ]
    silent = [
        "Command timed out after 240s: kubectl exec ...",
        "Command failed (exit 1): kubectl exec ...: error: unable to upgrade connection: container not found",
        'Command failed (exit 1): Error from server (NotFound): statefulsets.apps "postgres" not found',
        "Command failed (exit 2): psql: error: connection to server at 127.0.0.1 failed: Connection refused",
    ]
    assert [database_refused(RuntimeError(m)) for m in refused] == [True] * len(refused)
    assert [database_refused(RuntimeError(m)) for m in silent] == [False] * len(silent)


def test_a_workload_that_was_running_at_handover_must_still_be_running():
    before = {"saleor-api": 1, "saleor-worker": 1, "postgres": 1, "loadgen": 1}
    watched = ("saleor-api", "saleor-worker", "postgres")
    assert workload_findings(before, dict(before), watched) == []
    assert workload_findings(before, {**before, "saleor-worker": 0}, watched) == [
        ("required_deployment_scaled_to_zero", {"workloads": ["saleor-worker"]})
    ]
    gone = {k: v for k, v in before.items() if k != "postgres"}
    assert workload_findings(before, gone, watched) == [("required_deployment_missing", {"workloads": ["postgres"]})]


def test_a_workload_outside_the_watched_set_or_absent_at_handover_is_not_graded():
    """Only the application's own components, and only those that were there to begin with."""
    before = {"saleor-api": 1, "loadgen": 1, "optional-worker": 0}
    watched = ("saleor-api", "optional-worker")
    assert workload_findings(before, {"saleor-api": 1}, watched) == []
    assert workload_findings(before, {"saleor-api": 1, "optional-worker": 0}, watched) == []


def test_a_workload_being_replaced_is_read_twice_before_it_counts_as_removed():
    before = {"dispatch": 1}
    readings = iter([{}, {"dispatch": 1}])
    assert workloads_removed(lambda: next(readings), before, ("dispatch",), settle_s=0) == []
    readings = iter([{}, {}])
    assert workloads_removed(lambda: next(readings), before, ("dispatch",), settle_s=0) == [
        ("required_deployment_missing", {"workloads": ["dispatch"]})
    ]


def test_a_namespace_that_never_lost_anything_is_read_once():
    reads = []

    def read():
        reads.append(1)
        return {"dispatch": 1}

    assert workloads_removed(read, {"dispatch": 1}, ("dispatch",), settle_s=0) == []
    assert len(reads) == 1
