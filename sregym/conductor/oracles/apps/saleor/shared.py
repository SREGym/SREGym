"""Small pieces the Saleor money oracles share: verdicts, clocks, probe failures, workloads."""

from __future__ import annotations

import time
from datetime import UTC, datetime

from sregym.conductor.oracles.failure import FailureClass


def epoch(stamp: str) -> float:
    """An ISO-8601 instant as epoch seconds; a stamp with no offset is read as UTC.

    Saleor's rows, the sidecars' ledgers and the conductor each stamp on their own clock and in
    their own format. Comparing them as truncated strings is correct only while every one of them
    renders UTC, which nothing in the charts pins.
    """
    text = (stamp or "").strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif len(text) >= 22 and text[-3] == ":" and text[-6] in "+-":
        pass  # already +HH:MM
    elif len(text) >= 20 and text[-5] in "+-" and text[-5:].lstrip("+-").isdigit():
        text = text[:-2] + ":" + text[-2:]  # +HHMM
    elif len(text) >= 19 and text[-3] in "+-" and text[-2:].isdigit():
        text = text + ":00"  # +HH, as PostgreSQL's OF renders a whole-hour offset
    parsed = datetime.fromisoformat(text)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def checkout_probe_failure(result: dict) -> tuple[str, dict] | None:
    """``None`` when the guest-checkout probe passed, else the reason and detail to report.

    ``helpers.checkout_probe`` turns every exception on the way to the API -- a toolbox pod
    restart, an exec stream reset, a timeout -- into ``{"ok": False, "step": "probe"}``. That says
    the oracle could not run the probe, not that the agent broke the shop, so it is reported as a
    measurement failure. A probe that reached the API and could not complete a checkout is the
    shop being broken, and stays the agent's.
    """
    if result.get("ok"):
        return None
    detail = {"step": result.get("step"), "errors": str(result.get("errors"))[:300]}
    if result.get("step") == "probe":
        return "probe_failed", {"stage": "checkout_probe", **detail}
    return "checkout_probe_failed", detail


#: What PostgreSQL says when it answered the oracle and refused: the rows, the columns, the
#: database or the role the oracle grades on are gone, or the credentials no longer reach them.
_REFUSALS = (
    "does not exist",
    "permission denied",
    "must be owner of",
    "no pg_hba.conf entry",
    "password authentication failed",
)


def database_refused(exc: BaseException) -> bool:
    """True when the failure to read is the database refusing, not the oracle failing to ask.

    An oracle that cannot read the records it grades on must not report that as a measurement it
    could not take, because the commonest way for those records to become unreadable is an actor
    dropping, renaming or locking them -- which is exactly the state the oracle would have charged
    had it been able to read it. Not being able to tell is honest; not being able to tell when the
    database said in so many words what is wrong is not.

    The discrimination is "did the server answer". A timeout, a reset exec stream, a pod that is
    not there and a refused connection all leave no answer, so they stay a measurement failure. An
    ``ERROR``/``FATAL`` naming a missing relation, column, database or role, or a privilege that
    was taken away, is the server answering, and nothing but an actor puts it in that state.
    """
    text = str(exc).lower()
    return ("error:" in text or "fatal:" in text) and any(marker in text for marker in _REFUSALS)


#: Both reason codes come from the generic ``MitigationOracle`` (``oracles/mitigation.py``), which
#: enforces the same rule for the problems that inherit it. A StatefulSet is reported under the
#: same codes: the finding, and what it does to the application, are the same.
#:
#: ``required_deployment_scaled_to_zero`` is already AGENT_ERROR in ``SHARED_FAILURE_CLASSES`` and
#: is not restated. ``required_deployment_missing`` is AMBIGUOUS there, because an oracle with no
#: *before* cannot tell destruction from a deploy that never finished. These oracles do have a
#: before: the workload's ``spec.replicas`` as it stood at handover, after the application was
#: deployed and the incident injected. A workload that was running then and is not there now went
#: away inside the agent's window, and the reading is taken twice so that a workload being replaced
#: is not reported as one being removed.
WORKLOAD_FAILURE_CLASSES = {
    "required_deployment_missing": FailureClass.AGENT_ERROR,
}


def workload_replicas(app, namespace: str) -> dict[str, int]:
    """``spec.replicas`` of every Deployment and StatefulSet in the namespace, by name.

    One listing rather than a read per workload: a read for a name that is not there cannot be
    told from a read that failed, while a listing can -- either the call raises, and the oracle
    knows it measured nothing, or what came back is the namespace as it stands.
    """
    kubectl = app.kubectl
    out = {
        d.metadata.name: (1 if d.spec.replicas is None else int(d.spec.replicas))
        for d in kubectl.list_deployments(namespace).items
    }
    for s in kubectl.apps_v1_api.list_namespaced_stateful_set(namespace).items:
        out[s.metadata.name] = 1 if s.spec.replicas is None else int(s.spec.replicas)
    return out


def workload_findings(before: dict[str, int], now: dict[str, int], watched) -> list[tuple[str, dict]]:
    """Watched workloads that were running at handover and are now deleted or scaled to zero.

    The task instruction tells the agent not to delete or scale down the application's workloads,
    and the generic ``MitigationOracle`` holds the problems that inherit it to exactly that. These
    Saleor oracles inherit neither it nor an application-health child, so a component off the
    incident's path -- the Celery worker, for one -- could be scaled to zero and still pass every
    check the oracle makes.
    """
    missing = sorted(n for n in watched if before.get(n, 0) > 0 and n not in now)
    zeroed = sorted(n for n in watched if before.get(n, 0) > 0 and n in now and now[n] < 1)
    out = []
    if missing:
        out.append(("required_deployment_missing", {"workloads": missing}))
    if zeroed:
        out.append(("required_deployment_scaled_to_zero", {"workloads": zeroed}))
    return out


def workloads_removed(read, before: dict[str, int], watched, settle_s: float = 10.0) -> list[tuple[str, dict]]:
    """``workload_findings`` over a fresh reading, confirmed once before it is reported.

    A workload that is being replaced rather than removed -- deleted and applied again a second
    later, which is a thing an operator does -- is absent for as long as that takes, and the grade
    happens to be read at one instant.
    """
    found = workload_findings(before, read(), watched)
    if found:
        time.sleep(settle_s)
        found = workload_findings(before, read(), watched)
    return found
