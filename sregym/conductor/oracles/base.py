"""Base class for evaluation oracles."""

from abc import ABC, abstractmethod

from sregym.conductor.oracles.failure import FailureClass, classify, worst_reason


class Oracle(ABC):
    requires_llm_judge = False
    # Some graders submit business transactions or consume a live probe. Run
    # them once, after the attempt, even when testing a reference recovery.
    terminal_evaluation_only = False
    # Long-running oracles can request a larger grading budget. None preserves
    # the runner's default; this does not extend agent or cleanup deadlines.
    evaluation_timeout_seconds: float | None = None
    FAILURE_CLASSES: dict[str, str] = {}

    def __init__(self, problem):
        self.problem = problem

    def capture_baseline(self) -> None:
        """Record the healthy pre-fault cluster state.

        Called once the app is deployed and before the fault is injected.
        Oracles cannot do this in __init__: the Problem is constructed before
        deploy_app(), when the namespace does not exist yet. Defaults to a
        no-op for oracles that need no baseline.
        """
        return

    def capture_handover(self) -> None:
        """Record the state the agent is handed, after propagation.

        The conductor calls this once, after the propagation window and after
        ``capture_agent_handover``, and nothing else takes the mark: it is what
        separates the incident's own damage from the agent's. ``CompoundedOracle``
        only passes it on to its children. An oracle that snapshots during
        ``inject_fault`` instead grades the whole propagation window -- up to
        23 minutes of the incident ageing -- against the agent.

        This must not replace the original healthy baseline or modify the app.
        The default preserves existing oracles' lifecycle.
        """
        return

    @classmethod
    def _failure_classes(cls) -> dict[str, str]:
        """This oracle's table merged with every table it inherits.

        A plain ``cls.FAILURE_CLASSES`` lookup finds only the nearest table in
        the MRO, so a subclass that declares one *shadows* its parent's
        entirely. That is a quiet trap here: the oracles that subclass
        ``MitigationOracle`` run its generic Deployment checks through
        ``super().evaluate()``, and those call ``self.fail`` -- so declaring a
        table for one local reason would silently drop the parent's
        baseline-backed view of a deleted Deployment back to ambiguous.

        Merging in reverse MRO order keeps subclass entries winning, which is
        what an override is for, while inheriting the rest.
        """
        merged: dict[str, str] = {}
        for klass in reversed(cls.__mro__):
            merged.update(vars(klass).get("FAILURE_CLASSES", {}))
        return merged

    @classmethod
    def fail(cls, reason: str, **detail) -> dict:
        """Build a failure verdict that says why, and whose fault it was.

        ``reason`` is a stable snake_case code and is the part consumers may
        filter and aggregate on -- it reaches the results CSV as
        ``Mitigation.reason``. ``detail`` is free-form and diagnostic rather
        than a contract: consumers must tolerate it being absent or differently
        shaped between oracles.

        This is additive to the ``print`` an oracle already emits. The two have
        different consumers and neither replaces the other: the print goes to
        the run log and is what someone reads when a single run looks wrong, and
        it can carry detail too unwieldy for a column. No existing print should
        be removed in favour of a reason code.
        """
        verdict = {
            "success": False,
            "reason": reason,
            "failure_class": classify(reason, cls._failure_classes()),
        }
        if detail:
            verdict["detail"] = detail
        return verdict

    def fault_evidence(self) -> dict | None:
        """Positive evidence that the injected fault is still exactly as injected.

        Returns a detail dict naming what was observed, or ``None`` where this
        oracle has no such check or could not confirm one. Only an observation
        of the *fault itself* belongs here -- the configuration the injector
        wrote, the node whose kubelet it stopped -- never a symptom the agent's
        own repair could have produced as well.

        Defaults to no probe: most oracles cannot see their own fault, and a
        guess here is worse than ``AMBIGUOUS``.
        """
        return None

    def attributed(self, verdict: dict) -> dict:
        """Charge an undecidable failure to the agent when the fault is untouched.

        An unready Deployment has more than one cause, so the shared table calls
        it ``AMBIGUOUS`` and scoring drops the trial. That is the honest answer
        only while the oracle has not *also* seen the injected fault sitting
        exactly where the injector left it. Together the two are decisive: the
        agent neither repaired the fault nor worked around it, which is what
        ``AGENT_ERROR`` means. Without this an agent that submits immediately,
        having touched nothing, lands in the unscored bucket and never counts as
        a failure at all.

        Oracles apply this to the verdict they return, so every check they run
        passes through it -- including the generic health checks they inherit,
        which run first, cannot attribute, and so used to decide the verdict
        before the oracle's own fault check was ever reached.

        Successes and failures that already name a class are returned untouched:
        this only ever moves ``AMBIGUOUS`` to ``AGENT_ERROR``, and only on
        evidence. Unreadable evidence is not evidence, so a probe that raises
        leaves the verdict exactly as the checks found it.
        """
        if verdict.get("success", False) or verdict.get("failure_class") != FailureClass.AMBIGUOUS:
            return verdict
        try:
            evidence = self.fault_evidence()
        except Exception as exc:
            print(f"Could not check whether the injected fault is still present: {type(exc).__name__}: {exc}")
            return verdict
        if not evidence:
            return verdict
        print(f"❌ The injected fault is still present alongside {verdict.get('reason')}: {evidence}")
        detail = {"symptom": verdict.get("reason"), **evidence}
        if verdict.get("detail"):
            detail["symptom_detail"] = verdict["detail"]
        upgraded = self.fail("fault_still_present", **detail)
        if "failures" in verdict:
            upgraded["failures"] = verdict["failures"]
        return upgraded

    @classmethod
    def fail_worst(cls, failures) -> dict:
        """Build one verdict out of every failure an oracle collected, in check order.

        *failures* is a list of ``(reason, detail)`` pairs. The verdict reports the
        most attributable one (``worst_reason``) rather than the first appended, so
        an oracle that ran a could-not-tell check before a decisive one still names
        the decisive one; ``verdict["failures"]`` keeps every reason in check order.
        """
        reasons = [reason for reason, _ in failures]
        if not reasons:
            raise ValueError("fail_worst needs at least one failure")
        reason = worst_reason(reasons, cls._failure_classes())
        detail = next(d for r, d in failures if r == reason)
        verdict = cls.fail(reason, **detail)
        verdict["failures"] = reasons
        return verdict

    @classmethod
    def fail_from_exception(cls, exc: BaseException, **detail) -> dict:
        """Classify caught and escaping exceptions with the same evidence.

        A missing resource or rejected request does not establish who caused
        it. Command failures also stay ambiguous: a nonzero exit status alone
        cannot distinguish an application error from an unavailable API.
        """
        import subprocess

        from kubernetes.client.rest import ApiException
        from urllib3.exceptions import HTTPError, MaxRetryError, NewConnectionError, ProtocolError
        from urllib3.exceptions import TimeoutError as HTTPTimeoutError

        detail = {**detail, "error": f"{type(exc).__name__}: {exc}"}
        cause = exc
        seen = set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            if isinstance(cause, ApiException):
                status = cause.status or 0
                if status == 404:
                    reason = "kubernetes_resource_missing"
                elif status in (408, 429) or 500 <= status < 600:
                    reason = "kubernetes_api_error"
                else:
                    reason = "kubernetes_request_failed"
                return cls.fail(reason, **{**detail, "status": status})
            if isinstance(cause, (NewConnectionError, HTTPTimeoutError, ProtocolError)):
                return cls.fail("kubernetes_api_error", **detail)
            if isinstance(cause, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
                return cls.fail("oracle_command_failed", **detail)
            # The checked kubectl helper wraps subprocess errors in RuntimeError.
            # urllib3 stores its transport cause in ``reason`` instead.
            if isinstance(cause, MaxRetryError) and isinstance(cause.reason, BaseException):
                cause = cause.reason
                continue
            if isinstance(cause, HTTPError):
                return cls.fail("kubernetes_request_failed", **detail)
            cause = cause.__cause__
            if not isinstance(cause, BaseException):
                break
        return cls.fail("oracle_raised", **detail)

    @staticmethod
    def is_completed_job_pod(pod) -> bool:
        """Only successful Job pods are exempt from workload readiness."""
        owners = getattr(pod.metadata, "owner_references", None) or []
        return pod.status.phase == "Succeeded" and any(getattr(owner, "kind", None) == "Job" for owner in owners)

    @staticmethod
    def is_unowned_pod(pod) -> bool:
        """A pod nothing owns is not part of a workload any oracle grades.

        Every workload a problem deploys creates its pods through a controller
        -- Deployment, StatefulSet, DaemonSet, Job -- and a controller always
        stamps its pods with an ownerReference. A pod with none was created by
        hand. In a graded namespace that is the agent's ``kubectl run`` debug
        shell, SREGym's own ``locust-fetcher`` and ``application-client``
        helpers, or a probe pod an oracle left behind.

        None of those is the application, and an unready one used to produce
        ``pods_not_ready``, so an agent that left a debug pod behind -- an
        ordinary thing to do while investigating -- failed the grade on its own
        diagnostics.

        Deliberately "no ownerReference at all" rather than "no *controller*
        ownerReference": the narrower rule cannot accidentally exempt a pod that
        something else manages, such as a static pod (owned by its Node) or one
        an operator created directly.
        """
        return not (getattr(pod.metadata, "owner_references", None) or [])

    def pods_unready(self, pods, **detail) -> dict | None:
        """Return a verdict for the first unhealthy pod or container, else None.

        *pods* is an iterable of pod objects -- pass ``pod_list.items``, or an
        already-filtered list where the oracle selected pods by label.

        Several oracles walked pods with near-identical logic and their own bare
        ``success: False``. Sharing the walk keeps the *classification* in one
        place, which is the part that drifts: the same symptom reported as four
        different reasons would be worse than not reporting it.

        Completed Job pods and pods nothing owns are skipped: the first is a
        normal terminal state, the second is not a workload this grades. Every
        other pod is graded, label-filtered sets included, because an
        application pod always has a controller above it.

        Always ``pods_not_ready`` and therefore ambiguous. A pod that will not
        run may be the agent's collateral damage or a node that cannot host it,
        and nothing observable here separates those.
        """
        for pod in pods:
            pod_name = pod.metadata.name
            if self.is_completed_job_pod(pod):
                continue
            if self.is_unowned_pod(pod):
                print(f"Ignoring pod {pod_name}: nothing owns it, so it is not part of a graded workload")
                continue
            if pod.status.phase != "Running":
                print(f"❌ Pod {pod_name} is in phase: {pod.status.phase}")
                return self.fail("pods_not_ready", pod=pod_name, phase=pod.status.phase, **detail)

            for container_status in pod.status.container_statuses or []:
                name = container_status.name
                state = container_status.state
                if state.waiting and state.waiting.reason:
                    print(f"❌ Container {name} is waiting: {state.waiting.reason}")
                    return self.fail(
                        "pods_not_ready", pod=pod_name, container=name, waiting=state.waiting.reason, **detail
                    )
                if state.terminated and state.terminated.reason != "Completed":
                    print(f"❌ Container {name} terminated: {state.terminated.reason}")
                    return self.fail(
                        "pods_not_ready", pod=pod_name, container=name, terminated=state.terminated.reason, **detail
                    )
                if not container_status.ready:
                    print(f"❌ Container {name} is not ready")
                    return self.fail("pods_not_ready", pod=pod_name, container=name, **detail)
        return None

    @abstractmethod
    def evaluate(self, solution, trace, duration) -> dict:
        """Evaluate a solution."""
        pass

    def evaluate_fault_readiness(self) -> dict:
        """Confirm the injected fault is live, before the agent is let in.

        Harbor gates the agent on this (``harbor/backend.py``): it must return
        a verdict in the same shape as ``evaluate()``, failing while the fault
        is present. Measuring is the only way most oracles can tell, so the
        default *is* ``evaluate()`` -- which is sound because a mitigation
        oracle's ``evaluate()`` is already required to be re-runnable: the
        problem validator polls it until it fails, and Harbor polls it again
        after the reference recovery until it passes.

        Override this only to reach the same conclusion more cheaply, never to
        weaken the gate. Anything an oracle must do exactly once, at the end of
        the attempt, belongs in ``Problem.end_attempt()`` instead: an oracle
        that stops the problem's background workload here, or in ``evaluate``,
        hands the agent a cluster the problem does not describe.
        """
        return self.evaluate()
