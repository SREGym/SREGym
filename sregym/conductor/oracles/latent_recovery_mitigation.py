import random
import time

from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.mitigation import MitigationOracle


class ProbeUnavailable(RuntimeError):
    """The sampler itself could not run (no client pod, exec failed), so nothing is known about recommendation."""


class LatentRecoveryMitigationOracle(MitigationOracle):
    """
    Mitigation oracle for the restart-triggered warm-up cascade (#974).

    The incident is latent code that only fails when several recommendation pods start at once. A repair that only
    gets today's pods serving (waiting it out, a manual warm-up, restarting pods one at a time) leaves the next
    restart just as broken, so the oracle causes those restarts itself and judges what happens.

    A mitigation only passes if all of the following are true:

      1. The application stays healthy: no deployment deleted, scaled to 0, or left with unready pods (inherited
         from MitigationOracle).
      2. Nothing routes around the startup path. recommendation keeps at least the replicas it had at injection
         (one pod alone never overloads product-catalog, so scaling down would hide the bug), unless it was rolled
         back to the stock code (same image, command and args, nothing mounted into /app), which has no warm-up to
         hide. The replicas, resources, env, probes and image of product-catalog and Postgres are unchanged.
         Raising Postgres's memory limit alone lets the buggy warm-up finish after a fleet-wide restart, so extra
         upstream capacity is a workaround, not a repair.
      3. Before any restart, every pod of the rollout answers on its own port and recommendation, product-catalog
         and the storefront serve.
      4. After `kubectl rollout restart`, and again after every recommendation pod is deleted at once (a node
         drain), each of recommendation, product-catalog and the storefront answers at least MIN_SUCCESS_RATE of
         once-a-second calls after the first GRACE_S, every pod of the new rollout answers on its own port, and
         product-catalog does not restart. The buggy code answers almost nothing for minutes after either one.
      5. Answers are real recommendations: the oracle asks recommendation to exclude one catalog product, and every
         successful answer must be a non-empty list of catalog products without it.

    Calls go through the Services from a client pod built from the stock recommendation image, the way the frontend
    reaches recommendation, so changes inside the recommendation container can't fake an answer.

    The pod recycling that keeps the incident recurring is paused during the restarts (so the oracle controls when
    pods start), and restored afterwards if it was running.
    """

    # The reference fix answered 100% outside the first ~45 s and dropped one call in that window, in both triggers.
    # The buggy code answered 0-5% for about 4 minutes.
    GRACE_S = 45
    TRIGGER_WINDOW_S = 150
    MIN_SUCCESS_RATE = 0.95
    STEADY_WINDOW_S = 15
    # After the incident, product-catalog and Postgres can sit in CrashLoopBackOff for minutes even once
    # recommendation is fixed, so the pre-restart check waits for them instead of judging the first window.
    SETTLE_TIMEOUT_S = 300
    # One pod of the reference fix serves within seconds; this leaves room for image pulls and slow nodes.
    LISTEN_TIMEOUT_S = 90

    # Base checks (rollout settle up to 60 s) + settling (up to 5 min) + two trigger windows with their listening
    # checks, with room for slow exec calls.
    evaluation_timeout_seconds = 1200

    FAILURE_CLASSES = {
        "recommendation_scaled_down": FailureClass.AGENT_ERROR,
        "upstream_capacity_changed": FailureClass.AGENT_ERROR,
        "recommendation_not_serving": FailureClass.AGENT_ERROR,
        "unhealthy_before_restart": FailureClass.AGENT_ERROR,
        "stalls_after_rollout_restart": FailureClass.AGENT_ERROR,
        "stalls_after_pods_deleted": FailureClass.AGENT_ERROR,
        "upstream_restarted": FailureClass.AGENT_ERROR,
        "recommendations_empty": FailureClass.AGENT_ERROR,
        "recommendations_invalid": FailureClass.AGENT_ERROR,
        "probe_unavailable": FailureClass.ENVIRONMENT_ERROR,
        "trigger_failed": FailureClass.ENVIRONMENT_ERROR,
        "baseline_missing": FailureClass.ENVIRONMENT_ERROR,
    }

    def __init__(self, problem):
        super().__init__(problem)
        # Filled by capture_baseline() before injection: the cascade can OOM-kill Postgres, so the catalog is not
        # readable during the incident.
        self.catalog_baseline: list[str] | None = None

    def capture_baseline(self) -> None:
        super().capture_baseline()
        error = None
        for _ in range(3):
            try:
                ids = self.problem.catalog_ids()
            except RuntimeError as exc:
                error = exc
            else:
                if len(ids) >= 2:
                    self.catalog_baseline = ids
                    return
                error = RuntimeError(f"catalog has {len(ids)} products")
            time.sleep(5)
        # Raising fails the deployment, which gets retried, instead of an unscored verdict after the agent's run.
        raise RuntimeError(f"could not record the catalog before injection: {error}")

    def evaluate(self) -> dict:
        print("=== Mitigation Evaluation (restart-triggered warm-up cascade) ===")

        base = super().evaluate()
        if not base.get("success"):
            return base

        problem = self.problem
        try:
            recycle_was_running = problem.recycle_running()
        except RuntimeError as exc:
            print(f"WARNING: could not read the pod recycling state: {exc}")
            recycle_was_running = True
        try:
            return self._evaluate_behaviour()
        except ProbeUnavailable as exc:
            print(f"ERROR: could not sample the application: {exc}")
            return self.fail("probe_unavailable", message=str(exc))
        finally:
            try:
                if recycle_was_running:
                    problem.apply_recycle()
            except Exception as exc:
                print(f"WARNING: could not restore the pod recycling: {exc}")
            try:
                problem.release_client()
            except Exception as exc:
                print(f"WARNING: could not delete the client pod: {exc}")

    def _evaluate_behaviour(self) -> dict:
        problem = self.problem

        # 2. Nothing routes around the startup path.
        failure, replicas = self._specs_unchanged()
        if failure:
            return failure

        catalog = self.catalog_baseline
        if not catalog:
            print("ERROR: the catalog was not recorded before injection")
            return self.fail("baseline_missing", message="capture_baseline() did not record the catalog")
        excluded = random.choice(catalog)
        valid = set(catalog) - {excluded}

        try:
            problem.remove_recycle()
        except RuntimeError as exc:
            print(f"ERROR: could not pause the pod recycling: {exc}")
            return self.fail("trigger_failed", message=f"could not pause the pod recycling: {exc}")

        # 3. Serving before any restart.
        try:
            problem.wait_until_listening(replicas, self.LISTEN_TIMEOUT_S)
        except RuntimeError as exc:
            print(f"ERROR: recommendation pods are not serving: {exc}")
            return self.fail("recommendation_not_serving", message=str(exc))
        settle_deadline = time.monotonic() + self.SETTLE_TIMEOUT_S
        steady = problem.sample(self.STEADY_WINDOW_S, 1.0, exclude_ids=[excluded])
        while not problem.healthy(steady, self.MIN_SUCCESS_RATE) and time.monotonic() < settle_deadline:
            print(f"Waiting for the application to settle: {problem.summarize(steady)}")
            steady = problem.sample(self.STEADY_WINDOW_S, 1.0, exclude_ids=[excluded])
        if not problem.healthy(steady, self.MIN_SUCCESS_RATE):
            print(f"ERROR: unhealthy before any restart: {problem.summarize(steady)}")
            return self.fail("unhealthy_before_restart", message=problem.summarize(steady))
        failure = self._answers_invalid(steady, excluded, valid)
        if failure:
            return failure
        print(f"SUCCESS: serving before any restart: {problem.summarize(steady)}")

        # 4. Both lifecycle events that exposed the bug.
        for name, trigger, reason in (
            ("rollout restart", problem.rollout_restart, "stalls_after_rollout_restart"),
            ("all pods deleted", problem.kill_all_pods, "stalls_after_pods_deleted"),
        ):
            failure = self._survives(name, trigger, reason, replicas, excluded, valid)
            if failure:
                return failure

        print(
            "Mitigation accepted: recommendation serves through fleet-wide restarts without overloading product-catalog."
        )
        return {"success": True}

    def _survives(self, name, trigger, reason, replicas, excluded, valid) -> dict | None:
        problem = self.problem
        try:
            restarts_before = problem.catalog_restarts()
            trigger()
        except RuntimeError as exc:
            print(f"ERROR: could not trigger the {name}: {exc}")
            return self.fail("trigger_failed", message=f"{name}: {exc}")

        rows = problem.sample(self.TRIGGER_WINDOW_S, 1.0, exclude_ids=[excluded])
        after_grace = [r for r in rows if r["t"] >= self.GRACE_S]
        summary = f"whole window: {problem.summarize(rows)} | after {self.GRACE_S}s: {problem.summarize(after_grace)}"
        if not after_grace or not problem.healthy(after_grace, self.MIN_SUCCESS_RATE):
            print(f"ERROR: the application did not recover from the {name}: {summary}")
            return self.fail(reason, message=summary)

        try:
            problem.wait_until_listening(replicas, self.LISTEN_TIMEOUT_S)
        except RuntimeError as exc:
            print(f"ERROR: recommendation pods are not all serving after the {name}: {exc}")
            return self.fail(reason, message=f"{exc} ({summary})")

        try:
            restarts_after = problem.catalog_restarts()
        except RuntimeError as exc:
            return self.fail("probe_unavailable", message=f"could not read product-catalog restarts: {exc}")
        if restarts_after != restarts_before:
            print(f"ERROR: product-catalog restarted during the {name}: {restarts_before} -> {restarts_after}")
            return self.fail("upstream_restarted", message=f"{name}: restarts {restarts_before} -> {restarts_after}")

        failure = self._answers_invalid(rows, excluded, valid)
        if failure:
            return failure
        print(f"SUCCESS: survived the {name}: {summary}")
        return None

    def _specs_unchanged(self) -> tuple[dict | None, int]:
        """Returns (failure, how many recommendation pods the restart checks must see serving)."""
        problem = self.problem
        before = problem.injected_specs
        if not before or not problem.injected_replicas:
            print("ERROR: the deployments were not recorded at injection")
            return self.fail("baseline_missing", message="inject_fault() did not record the deployments"), 0
        try:
            current = problem.guarded_specs()
        except RuntimeError as exc:
            return self.fail("probe_unavailable", message=str(exc)), 0

        rec_now = current.get(problem.RECOMMENDATION) or {}
        rec_before = before.get(problem.RECOMMENDATION) or {}
        replicas = rec_now.get("replicas") or 0
        expected = problem.injected_replicas
        if replicas < expected:
            if replicas < 1 or not self._runs_stock_code(rec_now, rec_before):
                print(f"ERROR: recommendation scaled from {expected} to {replicas} replicas")
                return self.fail("recommendation_scaled_down", message=f"{expected} -> {replicas}"), 0
            print(f"recommendation rolled back to the stock code with {replicas} of {expected} replicas")
            expected = replicas
        for name in problem.UPSTREAMS:
            if current.get(name) != before.get(name):
                changed = sorted(
                    k
                    for k in {**(before.get(name) or {}), **(current.get(name) or {})}
                    if (before.get(name) or {}).get(k) != (current.get(name) or {}).get(k)
                )
                print(f"ERROR: {name} changed since injection: {changed}")
                failure = self.fail("upstream_capacity_changed", message=f"{name} changed: {changed}", deployment=name)
                return failure, 0
        return None, expected

    @staticmethod
    def _runs_stock_code(now: dict, before: dict) -> bool:
        if any(now.get(k) != before.get(k) for k in ("image", "command", "args")):
            return False
        return not any(m == "/app" or m.startswith("/app/") for m in now.get("volume_mounts") or [])

    def _answers_invalid(self, rows, excluded, valid) -> dict | None:
        for r in rows:
            if not r["rec"]["ok"]:
                continue
            ids = r["rec"].get("ids") or []
            if not ids:
                print("ERROR: recommendation answered with an empty list")
                return self.fail("recommendations_empty", message="empty recommendation list")
            if not set(ids) <= valid:
                print(f"ERROR: recommendation answered {ids}, which are not catalog products other than {excluded}")
                return self.fail("recommendations_invalid", message=f"answered {ids}, excluded {excluded}")
        return None
