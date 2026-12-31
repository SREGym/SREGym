"""The vocabulary for saying *why* an oracle failed, and whose fault it was.

A failed mitigation used to read identically whether the model did the wrong
thing or the cluster was broken underneath it. That is a benchmark-validity
problem rather than a reporting nicety: flaky infrastructure depresses scores
in a way indistinguishable from model incapability, and ``sregym/results/report.py``
folds those runs into its saturation decision as if they were difficulty.

Oracles supply a stable ``reason`` code; this module maps reasons to one of four
classes. The mapping is data rather than logic because it is a judgement the
oracle author is best placed to make, and judgements should be reviewable in one
place.
"""


class FailureClass:
    """Who or what a failure is attributable to.

    Deliberately four values and no more. ``AMBIGUOUS`` is a first-class answer,
    not a placeholder: when a connectivity probe fails, the honest verdict often
    *is* "cannot tell", and forcing that into either bucket is worse than
    admitting it. A problem whose failures are mostly ambiguous is telling you
    its oracle needs a better precondition -- which is useful signal, and is how
    the environment-health precondition gets prioritised.
    """

    #: The agent did the wrong thing, or did not do the right thing. The only
    #: class that should count against a model's score.
    AGENT_ERROR = "agent_error"

    #: The cluster was not fit to host the mitigation. Not the model's fault;
    #: these attempts should be excluded from scoring, not counted as failures.
    ENVIRONMENT_ERROR = "environment_error"

    #: SREGym's own fault -- an oracle raised, a helper had a bug. Never
    #: attributable to the model, and distinct from ENVIRONMENT_ERROR because it
    #: implicates our code rather than the infrastructure.
    HARNESS_ERROR = "harness_error"

    #: Genuinely undecidable from the oracle's vantage point.
    AMBIGUOUS = "ambiguous"


#: Every class, for validation and for tests that pin the closed set.
ALL_CLASSES = frozenset(
    {
        FailureClass.AGENT_ERROR,
        FailureClass.ENVIRONMENT_ERROR,
        FailureClass.HARNESS_ERROR,
        FailureClass.AMBIGUOUS,
    }
)

#: The verdicts a trial may be scored on: a success, or a failure the oracle can
#: attribute to the agent. Everything else is unscored and reported as an
#: infrastructure error, because a reward of 0 is a statement about the model and
#: these classes do not support one.
#:
#: An allow-list rather than a deny-list on purpose. ``classify()`` deliberately
#: falls back to ``AMBIGUOUS`` for an unmapped reason, so that adding a reason
#: code can never fail a run; under a deny-list that default bucket is also the
#: scored-as-failure bucket, and a reason nobody has classified yet is charged to
#: the model. Here the untriaged default is unscored until someone places it,
#: which is the honest direction to fail.
#:
#: Rendered into each generated Harbor task's ``tests/score.py`` -- see
#: ``sregym/harbor/adapter.py`` -- so the scorer in the task container cannot
#: drift from this table.
SCORED_CLASSES = frozenset({FailureClass.AGENT_ERROR})

#: Classes that establish nothing about the state of the injected fault: SREGym's
#: own code broke, or the cluster did. Harbor's post-injection readiness gate
#: skips them while it waits for the oracle to see the fault.
#:
#: Deliberately narrower than ``ALL_CLASSES - SCORED_CLASSES``. An ambiguous
#: failure is still a failure the oracle observed, so it is evidence that
#: *something* is wrong (readiness accepts it) without being evidence about who
#: caused it (scoring does not). The two sets answer different questions and are
#: defined together here so that staying different stays deliberate.
NOT_THE_FAULT = frozenset({FailureClass.ENVIRONMENT_ERROR, FailureClass.HARNESS_ERROR})


#: Precedence when several failures must collapse into one verdict, most
#: tainting first. Read it as "how much does this failure undermine our ability
#: to judge the model at all":
#:
#: - ENVIRONMENT_ERROR wins outright. If the cluster could not host the
#:   mitigation then the fault still being present tells us nothing about the
#:   model, so an environmental failure dominates even a decisive agent one.
#: - HARNESS_ERROR next, for the same reason one step closer to home: if our
#:   own code failed we have no verdict to report.
#: - AGENT_ERROR beats AMBIGUOUS, because a check that positively confirms the
#:   injected fault is still present is decisive evidence, and should not be
#:   diluted by a sibling check that merely could not tell.
_PRECEDENCE = (
    FailureClass.ENVIRONMENT_ERROR,
    FailureClass.HARNESS_ERROR,
    FailureClass.AGENT_ERROR,
    FailureClass.AMBIGUOUS,
)


#: Reason codes that recur across oracles, mapped once here so thirty-odd files
#: do not each invent a spelling for "the Deployment never came back".
#: Oracle-specific reasons belong in that oracle's own ``FAILURE_CLASSES``.
#:
#: The rule used to place a reason here, arrived at by sweeping every oracle
#: rather than guessed up front, is **who could have produced this state**:
#:
#: - Only an *actor* can delete an object, set replicas to zero, or edit a spec.
#:   Kubernetes does not do these things spontaneously. If the problem's own
#:   fault injection did not do it, the agent did -- so these are AGENT_ERROR.
#: - A stalled rollout or absent endpoint can also result from an agent's edits.
#:   These symptoms alone do not establish an environmental cause.
#: - Where both are plausible, AMBIGUOUS. Separating agent destruction from an
#:   incomplete deploy needs a *before* observation, which is what the
#:   environment-health precondition would add and which no oracle has today.
SHARED_FAILURE_CLASSES = {
    # -- The agent left the fault in place, or broke something --------------
    # Reserved for checks that positively confirm the injected fault, as opposed
    # to observing a symptom that has other possible causes.
    "fault_still_present": FailureClass.AGENT_ERROR,
    # Nothing environmental scales a Deployment to zero. No controller in the
    # baseline does it either -- the HPAs in these apps have minReplicas >= 1.
    # So this is an action, and if the problem did not take it, the agent did.
    # It is also the classic way to make a health check pass by demolition.
    "required_deployment_scaled_to_zero": FailureClass.AGENT_ERROR,
    # Same reasoning for a StatefulSet, and it needs saying separately because
    # the object survives by name: emptying one is the cheapest way past a
    # database pod a node-level fault has stranded, and neither the baseline
    # name check nor the pod walk can see it.
    "required_statefulset_scaled_to_zero": FailureClass.AGENT_ERROR,
    # Likewise: a replica count below one is a spec edit, not a symptom.
    "invalid_replica_count": FailureClass.AGENT_ERROR,
    # -- The environment could not host the work ---------------------------
    # Observability we grade *with* rather than grade. If Prometheus is
    # unreachable the oracle has no evidence, and that is the cluster's problem,
    # not the model's. This is the single most common cause of a spurious
    # mitigation failure, because AlertOracle backs 23 problems.
    "prometheus_unreachable": FailureClass.ENVIRONMENT_ERROR,
    # The API server refused or could not answer. Whatever the agent did, we
    # could not observe it.
    "kubernetes_api_error": FailureClass.ENVIRONMENT_ERROR,
    # -- The harness itself failed -----------------------------------------
    "oracle_raised": FailureClass.HARNESS_ERROR,
    # -- Undecidable -------------------------------------------------------
    # An object that is *gone* is the hard case, and the reason this table is
    # not simply split in two. A missing Deployment or namespace may be agent
    # destruction, or a deploy that never completed -- and at judgement time,
    # with no pre-mitigation observation to compare against, those look
    # identical. Calling them environmental would quietly forgive an agent that
    # deleted its way to a passing health check; calling them agent errors would
    # blame the model for a broken deploy. Neither is honest yet.
    "required_deployment_missing": FailureClass.AMBIGUOUS,
    "required_deployment_not_rolled_out": FailureClass.AMBIGUOUS,
    "kubernetes_resource_missing": FailureClass.AMBIGUOUS,
    "kubernetes_request_failed": FailureClass.AMBIGUOUS,
    "oracle_command_failed": FailureClass.AMBIGUOUS,
    "namespace_missing": FailureClass.AMBIGUOUS,
    "no_deployments_found": FailureClass.AMBIGUOUS,
    "no_pods_found": FailureClass.AMBIGUOUS,
    "no_matching_pods": FailureClass.AMBIGUOUS,
    # Symptoms with more than one plausible cause. A Service with no ready
    # endpoints may be the model's doing or a node that lost its network
    # sandbox; the oracle cannot tell from here.
    "no_ready_endpoints": FailureClass.AMBIGUOUS,
    "no_active_replicaset": FailureClass.AMBIGUOUS,
    "connectivity_probe_failed": FailureClass.AMBIGUOUS,
    "pods_not_ready": FailureClass.AMBIGUOUS,
    "deployment_replicas_unready": FailureClass.AMBIGUOUS,
    # A rollout that has not converged *and* we did not wait: distinct from
    # ``required_deployment_not_rolled_out``, which waited out a timeout.
    "rollout_not_settled": FailureClass.AMBIGUOUS,
}


def classify(reason: str, overrides: dict | None = None) -> str:
    """Return the failure class for *reason*.

    *overrides* is an oracle's own mapping, consulted before the shared one so a
    single oracle can take a different view of a shared reason code without
    editing the shared table.

    An unmapped reason classifies as ``AMBIGUOUS`` rather than raising. Adding a
    new reason code must never be able to fail a run -- the classification is
    metadata, and metadata should not be load-bearing for whether a run
    completes.
    """
    if overrides and reason in overrides:
        return overrides[reason]
    return SHARED_FAILURE_CLASSES.get(reason, FailureClass.AMBIGUOUS)


def worst(classes) -> str:
    """Collapse several failure classes into the one that dominates.

    Used where a verdict aggregates children -- see ``CompoundedOracle``. Empty
    input yields ``AMBIGUOUS``: something failed (or we would not be here) but
    nothing said why.
    """
    present = set(classes)
    for candidate in _PRECEDENCE:
        if candidate in present:
            return candidate
    return FailureClass.AMBIGUOUS


def worst_reason(reasons, overrides: dict | None = None) -> str | None:
    """The reason code that should become the verdict, out of every one an oracle collected.

    Oracles that run all their checks and append failures in check order used to
    report ``failures[0]``, which names whichever check happens to run first.
    That is the wrong reason whenever an earlier check could not tell and a later
    one could: a decisive ``agent_error`` then reaches the results CSV as "the
    oracle could not tell" and, under the scoring rule, is dropped from the
    denominator instead of being charged.

    Order by ``_PRECEDENCE`` instead -- the same ranking ``worst`` applies to
    classes -- and keep check order within a class, so the verdict names the most
    attributable failure the oracle actually found and ties still read in the
    order the author arranged. Returns ``None`` for no failures.
    """
    reasons = list(reasons)
    if not reasons:
        return None
    rank = {name: index for index, name in enumerate(_PRECEDENCE)}
    return min(reasons, key=lambda reason: rank.get(classify(reason, overrides), len(_PRECEDENCE)))


def worst_failure(failures, overrides=None):
    """``worst_reason`` for oracles that collect ``(reason, detail)`` pairs.

    Same ordering, so the two cannot drift: the dominant class wins and list
    order breaks ties within it.
    """
    failures = list(failures)
    if not failures:
        return None
    chosen = worst_reason([reason for reason, _ in failures], overrides)
    for failure in failures:
        if failure[0] == chosen:
            return failure
    return failures[0]
