"""SREGym backend process of a Harbor task.

``docker/harbor/start.sh`` starts the task container's k3s cluster, then runs
this module as root. It deploys the configured problem, injects its fault and
exposes SREGym's filtered Kubernetes API proxy to the agent, which runs as an
unprivileged user in the same container. It then stays alive: several mitigation oracles compare
against a baseline captured in memory immediately before injection, so grading
must use this same problem object rather than a fresh process.

Interfaces (see ``sregym.harbor.protocol``):

- ``SHARED_DIR``: ``state``, ``status.json`` and the agent ``kubeconfig``.
- ``0.0.0.0:API_PORT``: ``GET /status``; ``POST /oracle/recover`` runs the
  problem's reference repair for Harbor's oracle agent, then waits until the
  mitigation oracle passes. It runs only when Harbor's oracle agent has copied
  the task's solution into the container as root (``ORACLE_SOLUTION_PATH``),
  which other agents never get and the agent user cannot create.
- ``127.0.0.1:GRADE_PORT``: ``POST /grade`` evaluates the mitigation oracle once
  and caches the verdict. It requires the per-trial token in
  ``GRADE_TOKEN_PATH``, readable by root only; the task's verifier sends it
  after killing the agent's processes.
"""

import argparse
import asyncio
import grp
import hmac
import json
import logging
import math
import os
import pwd
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol

from sregym.conductor.oracles import failure
from sregym.harbor import protocol, selftest
from sregym.harbor.oracles import iter_oracles

logger = logging.getLogger("all.sregym.harbor")

DEPLOY_ATTEMPTS = 2
RECOVERY_READY_TIMEOUT_S = 600
# After the reference recovery, poll the mitigation oracle until it passes, as
# SREGym's problem validator does. Alert-based oracles keep failing for minutes
# after recover_fault() returns, until rate-based alerts clear.
RECOVERY_SETTLE_TIMEOUT_S = 600
RECOVERY_SETTLE_INTERVAL_S = 15
# Before the agent starts, poll the oracle until it fails, as SREGym's problem
# validator does (tests/integration/validate_problem.py): alerts fire minutes
# after the fault is injected, and an agent that stopped before then would pass.
# Longer than the validator's 5 minutes: on a 4-CPU sandbox some alerts (a
# 5-minute rate window, then `for: 2m`) had not fired by then.
FAULT_LIVE_TIMEOUT_S = 600
FAULT_LIVE_INTERVAL_S = 15
# Oracle failure classes that say nothing about the fault. Imported rather than
# respelled: the same table decides, in failure.py, which verdicts a trial may be
# scored on, and a reason code must not mean "establishes nothing" here and "the
# model failed" an hour later at grading time.
NOT_THE_FAULT = failure.NOT_THE_FAULT
# Generic health oracles deliberately classify an unready rollout as ambiguous,
# even when it is the injected fault. Preserve their existing readiness contract.
# Missing SLO measurements, however, do not establish any observed violation.
UNMEASURED_SLO_REASONS = frozenset({"slo_no_rounds", "slo_incomplete_measurement"})
# Written to the trial's logs when setup fails: what the cluster looked like.
CLUSTER_SNAPSHOT_NAME = "cluster-state.txt"


class ProblemSession(Protocol):
    """The problem lifecycle the backend drives. Replaced by a fake in tests."""

    def setup(self) -> str:
        """Deploy and inject the fault. Returns the agent kubeconfig path."""

    def grade(self) -> dict:
        """Evaluate the mitigation oracle against the current cluster state."""

    def recover(self) -> None:
        """Apply the problem's reference recovery."""

    def close(self) -> None:
        """Release local listeners before exit."""


def _request_failures(detail: dict) -> bool:
    """Whether one judged round shows requests measured failing.

    A temporal gap cannot certify recovery, but does not erase requests that
    were actually measured failing. Require real response statistics and the
    existing SLO's error/timeout violation, not low sample counts or low
    throughput alone. Recovery/final grading remain unchanged.
    """
    try:
        if not (detail["requests"] > 0 and detail["rps"] > 0 and detail["p99_ms"] is not None):
            return False
        return any(
            math.isfinite(detail.get(metric, 0))
            and 0 < detail.get(metric, 0) <= 1
            and any(reason.startswith(metric + "=") for reason in detail.get("violations", []))
            for metric in ("error_ratio", "timeout_ratio")
        )
    except (KeyError, TypeError):
        return False


def _window_evidence(window: dict, min_rounds: int, *, now: float, source: str) -> dict | None:
    """Readiness evidence from one judged SLO window, or None if it proves nothing.

    A complete violated window proves the fault. An incomplete one does when at
    least ``min_rounds`` distinct rounds, including the latest, measured
    request failures. Either way the latest round must be recent.
    """
    details = window.get("details") or []
    complete = window.get("measurement_complete") is True
    if not complete and not (
        len({detail.get("time") for detail in details if _request_failures(detail)}) >= min_rounds
        and details
        and _request_failures(details[-1])
    ):
        return None
    try:
        latest = max(float(detail["time"]) for detail in details)
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(latest) or not -10 <= now - latest <= 120:
        return None
    return {
        "success": False,
        "reason": "slo_violated" if complete else "fault_still_present",
        "failure_class": "agent_error",
        "detail": {
            "readiness_evidence": source if complete else "validated_request_failures",
            "window": window,
        },
    }


def slo_fault_evidence(gates: dict | None, problem_id: str, min_rounds: int, *, now: float) -> dict | None:
    """Reuse positive, recent injection evidence; gaps alone never prove a fault."""
    if not isinstance(gates, dict) or gates.get("problem_id") != problem_id:
        return None
    if not all(
        gates.get(key) is True for key in ("impact_pass", "observability_pass", "integrity_pass", "no_leak_pass")
    ):
        return None
    baseline, impact = gates.get("baseline") or {}, gates.get("impact") or {}
    if not (
        baseline.get("healthy") is True
        and baseline.get("measurement_complete") is True
        and baseline.get("rounds", 0) >= 3
        and impact.get("violated") is True
        and impact.get("rounds", 0) >= min_rounds
        and gates.get("request_symptoms")
    ):
        return None
    return _window_evidence(impact, min_rounds, now=now, source="validated_injection_gates")


def slo_measurement_evidence(verdict: dict, min_rounds: int, *, now: float) -> dict | None:
    """Prove a fault from a fresh SLO grade that could not complete its measurement.

    A fault that stalls every request for a whole wrk2 round leaves that round
    without a latency histogram, so the window is incomplete and the grade
    ambiguous, although the other rounds measured requests failing. Those
    rounds are evidence under the same rule as incomplete injection gates.
    """
    if verdict.get("reason") != "slo_incomplete_measurement":
        return None
    detail = verdict.get("detail") or {}
    window = detail.get("window") or {}
    if (detail.get("integrity") or {}).get("intact") is False or window.get("violated") is not True:
        return None
    if window.get("measurement_complete") is True:
        return None
    return _window_evidence(window, min_rounds, now=now, source="validated_request_failures")


def grade_visible_alerts_only(problem) -> None:
    """Make an alert-graded problem ignore alerts on workloads hidden from the agent.

    The API proxy hides SREGym's load generators from the agent, so it cannot
    fix their alerts. On a 4-CPU sandbox they fire often: the load generator is
    CPU-throttled, and a replaced pod's alerts escape the oracle's baseline.
    """
    from sregym.conductor.oracles.alert_oracle import AlertOracle

    for oracle in iter_oracles(getattr(problem, "mitigation_oracle", None)):
        if isinstance(oracle, AlertOracle):
            oracle.ignore_hidden_workloads = True


class ConductorSession:
    """Runs one problem through SREGym's Conductor, as ``main.py`` does."""

    def __init__(self, problem_id: str, *, advertise_host: str, proxy_port: int, steady_state_s: int = 0):
        self.problem_id = problem_id
        self.advertise_host = advertise_host
        self.proxy_port = proxy_port
        self.steady_state_s = steady_state_s
        self.conductor = None

    def setup(self) -> str:
        from sregym.conductor.conductor import Conductor, ConductorConfig
        from sregym.service.internet_policy import InternetAccessMode, InternetPolicy
        from sregym.service.kubectl import ContainerPlatformError

        # Harbor controls the agent's network access; the cluster boundary used
        # by SREGym's filtered local runs does not apply to this agent.
        config = ConductorConfig(
            deploy_loki=False,
            internet_policy=InternetPolicy(mode=InternetAccessMode.OPEN),
            k8s_proxy_listen_host="0.0.0.0",
            k8s_proxy_listen_port=self.proxy_port,
            k8s_proxy_advertise_host=self.advertise_host,
            # None keeps the problem's own baseline_duration_s (0 for most).
            baseline_override_s=self.steady_state_s or None,
            stages=("mitigation",),
        )
        self.conductor = Conductor(config=config)
        self.conductor.problem_id = self.problem_id

        for attempt in range(1, DEPLOY_ATTEMPTS + 1):
            try:
                asyncio.run(self.conductor.start_problem())
                break
            except ContainerPlatformError:
                raise
            except Exception:
                logger.exception(f"start_problem failed (attempt {attempt}/{DEPLOY_ATTEMPTS})")
                if attempt == DEPLOY_ATTEMPTS:
                    raise
                # start_problem() removes leftover app resources itself, but a
                # partially injected fault may also live outside the namespace.
                if self.conductor.fault_injected and self.conductor.problem is not None:
                    self.conductor.problem.recover_fault()

        grade_visible_alerts_only(self.conductor.problem)
        self.conductor.start_k8s_proxy()
        return self.conductor.get_agent_kubeconfig_path()

    @property
    def terminal_evaluation_only(self) -> bool:
        return getattr(self.conductor.problem.mitigation_oracle, "terminal_evaluation_only", False)

    def grade(self) -> dict:
        return self.conductor._evaluate_mitigation("")

    def check_fault(self) -> dict:
        """Readiness can prove a fault without repeating recovery-only waits.

        Never ``grade()``: that is the terminal path, and it ends the attempt
        (``Problem.end_attempt()``) before the agent has started it. Every
        oracle answers ``evaluate_fault_readiness()`` instead -- the compound
        oracle's own cheap composition, the base class's plain measurement for
        the rest -- so no oracle is excluded by its exact type.
        """
        from sregym.conductor.oracles.slo_oracle import SLOMitigationOracle

        problem = self.conductor.problem
        oracle = problem.mitigation_oracle
        if isinstance(oracle, SLOMitigationOracle):
            evidence = slo_fault_evidence(
                getattr(problem, "gates", None), self.problem_id, oracle.min_rounds, now=time.time()
            )
            if evidence is not None:
                logger.info(
                    f"[HARBOR] Injection evidence confirms the fault: {evidence['detail']['readiness_evidence']}"
                )
                return evidence
        verdict = oracle.evaluate_fault_readiness()
        if isinstance(oracle, SLOMitigationOracle):
            evidence = slo_measurement_evidence(verdict, oracle.min_rounds, now=time.time())
            if evidence is not None:
                logger.info("[HARBOR] Measured request failures confirm the fault despite an incomplete SLO window")
                return evidence
        return verdict

    def recover(self) -> None:
        problem = self.conductor.problem
        # Some tasks must keep their surge running until the verifier grades.
        getattr(problem, "recover_for_grading", problem.recover_fault)()
        namespaces = getattr(problem.app, "namespaces", None) or [problem.namespace]
        for namespace in namespaces:
            try:
                self.conductor.kubectl.wait_for_ready(namespace, max_wait=RECOVERY_READY_TIMEOUT_S)
            except Exception:
                # The grader waits for rollouts itself; this only avoids grading
                # the reference solution while its pods are still starting.
                logger.warning(f"Pods in {namespace} were not ready after recovery", exc_info=True)

    def close(self) -> None:
        if self.conductor is not None:
            self.conductor.stop_k8s_proxy()
            self.conductor.mcp_server.stop_port_forward()


def _write_atomic(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _pod_unready(pod: dict) -> bool:
    status = pod.get("status") or {}
    if status.get("phase") == "Succeeded":
        return False
    return status.get("phase") != "Running" or not all(c.get("ready") for c in status.get("containerStatuses") or [])


def _write_cluster_snapshot(path: Path, max_pods: int = 10) -> None:
    """Best effort: record nodes, pods, events and unready pods' details after a failed setup."""
    if shutil.which("kubectl") is None:
        return

    def kubectl(*args: str) -> str:
        try:
            done = subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"{type(exc).__name__}: {exc}\n"
        return done.stdout + done.stderr

    sections = [
        ("kubectl get nodes -o wide", kubectl("get", "nodes", "-o", "wide")),
        ("kubectl get pods -A -o wide", kubectl("get", "pods", "-A", "-o", "wide")),
        (
            "kubectl get events -A (latest 150)",
            "\n".join(kubectl("get", "events", "-A", "--sort-by=.lastTimestamp").splitlines()[-150:]),
        ),
    ]
    try:
        pods = json.loads(kubectl("get", "pods", "-A", "-o", "json")).get("items", [])
    except ValueError:
        pods = []
    for pod in [pod for pod in pods if _pod_unready(pod)][:max_pods]:
        namespace, name = pod["metadata"]["namespace"], pod["metadata"]["name"]
        sections.append(
            (f"kubectl describe pod -n {namespace} {name}", kubectl("describe", "pod", "-n", namespace, name))
        )
        for flag in ("", "--previous"):
            args = ["logs", "-n", namespace, name, "--all-containers", "--tail=80", *([flag] if flag else [])]
            sections.append((f"kubectl {' '.join(args)}", kubectl(*args)))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"===== {title}\n{body.rstrip()}\n\n" for title, body in sections))
    except OSError:
        logger.exception("[HARBOR] Could not write the cluster snapshot")


class Backend:
    """Owns the shared state files, HTTP listeners and the single grade."""

    def __init__(
        self,
        session: ProblemSession,
        *,
        problem_id: str,
        shared_dir: Path,
        output_dir: Path,
        grade_token: str | None = None,
        solution_path: Path = Path(protocol.ORACLE_SOLUTION_PATH),
        agent_user: str = protocol.AGENT_USER,
        recovery_settle_timeout_s: float = RECOVERY_SETTLE_TIMEOUT_S,
        recovery_settle_interval_s: float = RECOVERY_SETTLE_INTERVAL_S,
        fault_live_timeout_s: float = FAULT_LIVE_TIMEOUT_S,
        fault_live_interval_s: float = FAULT_LIVE_INTERVAL_S,
    ):
        self.session = session
        self.problem_id = problem_id
        self.shared_dir = shared_dir
        self.output_dir = output_dir
        self.solution_path = solution_path
        self.agent_user = agent_user
        self.grade_token = grade_token
        self.recovery_settle_timeout_s = recovery_settle_timeout_s
        self.recovery_settle_interval_s = recovery_settle_interval_s
        self.fault_live_timeout_s = fault_live_timeout_s
        self.fault_live_interval_s = fault_live_interval_s
        self.state = protocol.STATE_STARTING
        self.error: str | None = None
        # Grading, recovery and setup all act on the live cluster; never overlap them.
        self._lock = threading.Lock()
        self._grade: dict | None = None
        self._servers: list[ThreadingHTTPServer] = []

    # -- state ---------------------------------------------------------------

    def set_state(self, state: str, error: str | None = None) -> None:
        self.state = state
        self.error = error
        # The agent can read these files: never include the problem ID.
        status = {"state": state, "updated_at": _now()}
        if error:
            status["error"] = error
        _write_atomic(self.shared_dir / protocol.STATUS_NAME, json.dumps(status) + "\n")
        _write_atomic(self.shared_dir / protocol.STATE_NAME, state + "\n")
        logger.info(f"[HARBOR] Backend state: {state}{f' ({error})' if error else ''}")

    def setup(self) -> bool:
        self.set_state(protocol.STATE_DEPLOYING)
        try:
            with self._lock:
                kubeconfig = self.session.setup()
                self.set_state(protocol.STATE_CHECKING_FAULT)
                self._wait_until_fault_is_live()
            # Readable by any agent user; the file only grants the proxy's
            # filtered view of the cluster.
            shutil.copyfile(kubeconfig, self.shared_dir / protocol.KUBECONFIG_NAME)
            os.chmod(self.shared_dir / protocol.KUBECONFIG_NAME, 0o644)
        except BaseException as exc:
            logger.exception("[HARBOR] Problem setup failed")
            # Before the failed state: sregym-ready then fails the healthcheck
            # and Harbor collects the logs.
            _write_cluster_snapshot(self.output_dir / Path(protocol.LOG_DIR).name / CLUSTER_SNAPSHOT_NAME)
            self.set_state(protocol.STATE_FAILED, f"{type(exc).__name__}: {exc}")
            if not isinstance(exc, Exception):
                raise
            return False
        self.set_state(protocol.STATE_READY)
        return True

    # -- operations ----------------------------------------------------------

    def grade(self) -> dict:
        with self._lock:
            if self._grade is not None:
                return self._grade
            if self.state != protocol.STATE_READY:
                return {
                    "problem_id": self.problem_id,
                    "success": False,
                    "error": f"backend is {self.state}: {self.error or 'problem was not set up'}",
                    "graded_at": _now(),
                }
            started = time.monotonic()
            try:
                verdict = self.session.grade()
            except Exception as exc:
                from sregym.conductor.oracles.base import Oracle

                logger.exception("[HARBOR] Mitigation grading raised")
                # Classify it as the conductor does. Without a failure_class the
                # verifier can only report that it reached no attributable
                # verdict, which is true but says nothing about whose fault it
                # was, and the trial is dropped either way.
                verdict = {**Oracle.fail_from_exception(exc), "error": f"{type(exc).__name__}: {exc}"}
            self._grade = {
                "problem_id": self.problem_id,
                "success": verdict.get("success") is True,
                "mitigation": verdict,
                "graded_at": _now(),
                "duration_s": round(time.monotonic() - started, 3),
            }
            grade_path = self.output_dir / Path(protocol.GRADE_PATH).name
            _write_atomic(grade_path, json.dumps(self._grade, indent=2, default=str) + "\n")
            logger.info(f"[HARBOR] Mitigation verdict: {self._grade['success']}")
            return self._grade

    def recover(self) -> dict:
        with self._lock:
            if self.state != protocol.STATE_READY:
                raise RuntimeError(f"backend is {self.state}")
            if self._grade is not None:
                raise RuntimeError("the problem has already been graded")
            started = time.monotonic()
            self.session.recover()
            # Some oracles change the workload. Only the verifier may run them.
            if getattr(self.session, "terminal_evaluation_only", False):
                settled, checks = None, 0
            else:
                settled, checks = self._wait_until_mitigated()
            return {
                "recovered": True,
                "settled": settled,
                "checks": checks,
                "duration_s": round(time.monotonic() - started, 3),
            }

    def _wait_until_fault_is_live(self) -> int:
        """Poll the mitigation oracle after injection until it fails.

        Failures the oracle blames on the environment or on SREGym itself (an
        unreachable Prometheus, an oracle that raised) do not show the fault.
        Returns the number of checks it took, and raises if the oracle had not
        seen the fault by the timeout. Readiness evidence never becomes the
        final cached grade.
        """
        deadline = time.monotonic() + self.fault_live_timeout_s
        checks = 0
        while True:
            checks += 1
            try:
                logger.info(f"[HARBOR] Checking fault readiness (check {checks})")
                # Other sessions, including the self-test and external adapters,
                # retain their existing grading-based readiness contract.
                check_fault = getattr(self.session, "check_fault", self.session.grade)
                verdict = check_fault()
            except Exception:
                logger.exception("[HARBOR] Mitigation check after injection raised")
                verdict = {}
            if (
                verdict.get("success") is False
                and verdict.get("failure_class") not in NOT_THE_FAULT
                and verdict.get("reason") not in UNMEASURED_SLO_REASONS
            ):
                logger.info(f"[HARBOR] Readiness check accepted (check {checks})")
                return checks
            if time.monotonic() >= deadline:
                logger.warning(f"[HARBOR] Mitigation oracle has not seen the fault after injection: {verdict}")
                if verdict.get("success") is True:
                    seen = "it still passes, so any agent would"
                else:
                    seen = f"its last check failed with {verdict.get('reason') or verdict.get('error') or verdict}"
                raise RuntimeError(
                    f"the mitigation oracle had not seen the fault {self.fault_live_timeout_s:.0f}s after "
                    f"it was injected: {seen}"
                )
            time.sleep(self.fault_live_interval_s)

    def _wait_until_mitigated(self) -> tuple[bool, int]:
        """Poll the mitigation oracle after the reference recovery until it passes.

        The verifier grades once, right after the agent exits, and some oracles
        fail until the application's alerts catch up with the fix. Returns
        whether a check passed and how many ran. Nothing is cached: the
        verifier's grade is the one that counts.
        """
        deadline = time.monotonic() + self.recovery_settle_timeout_s
        checks = 0
        while True:
            checks += 1
            try:
                verdict = self.session.grade()
            except Exception:
                logger.exception("[HARBOR] Mitigation check after recovery raised")
                verdict = {}
            if verdict.get("success") is True:
                logger.info(f"[HARBOR] Mitigation oracle passed after recovery (check {checks})")
                return True, checks
            if time.monotonic() >= deadline:
                logger.warning(f"[HARBOR] Mitigation oracle still failing after recovery: {verdict}")
                return False, checks
            time.sleep(self.recovery_settle_interval_s)

    def oracle_solution_present(self) -> bool:
        """Whether Harbor's oracle agent has placed this task's solution here.

        The oracle agent copies solution/ into the container before it runs
        solve.sh; other agents never get it, and the agent user cannot create
        anything under /. The copy keeps the host user's uid (`docker compose
        cp`), so this checks that the agent user cannot have written the
        directory or the script rather than that root owns them.
        """
        try:
            directory = os.lstat(self.solution_path.parent)
            script = os.lstat(self.solution_path)
        except OSError:
            return False
        try:
            agent = pwd.getpwnam(self.agent_user)
            agent_uid = agent.pw_uid
            agent_gids = {agent.pw_gid} | {g.gr_gid for g in grp.getgrall() if self.agent_user in g.gr_mem}
        except KeyError:
            agent_uid, agent_gids = None, set()

        def agent_cannot_write(st: os.stat_result) -> bool:
            return (
                st.st_uid != agent_uid
                and not st.st_mode & 0o002
                and not (st.st_gid in agent_gids and st.st_mode & 0o020)
            )

        return (
            stat.S_ISDIR(directory.st_mode)
            and stat.S_ISREG(script.st_mode)
            and agent_cannot_write(directory)
            and agent_cannot_write(script)
        )

    # -- HTTP ----------------------------------------------------------------

    def _handler(self, routes: dict[tuple[str, str], Callable[[BaseHTTPRequestHandler], tuple[int, dict]]]):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                logger.debug(f"[HARBOR] {self.address_string()} {format % args}")

            def _dispatch(self, method: str):
                route = routes.get((method, self.path.split("?", 1)[0]))
                if route is None:
                    status, body = HTTPStatus.NOT_FOUND, {"error": "not found"}
                else:
                    try:
                        status, body = route(self)
                    except Exception as exc:
                        logger.exception(f"[HARBOR] {method} {self.path} failed")
                        status, body = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"}
                payload = (json.dumps(body, default=str) + "\n").encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._dispatch("GET")

            def do_POST(self):
                self._dispatch("POST")

        return Handler

    def _status(self, _request) -> tuple[int, dict]:
        body = {"state": self.state}
        if self.error:
            body["error"] = self.error
        return HTTPStatus.OK, body

    def _oracle_recover(self, request) -> tuple[int, dict]:
        if not self.oracle_solution_present():
            return HTTPStatus.FORBIDDEN, {"error": "oracle recovery runs only for Harbor's oracle agent"}
        try:
            return HTTPStatus.OK, self.recover()
        except RuntimeError as exc:
            return HTTPStatus.CONFLICT, {"error": str(exc)}

    def _grade_route(self, request) -> tuple[int, dict]:
        if self.grade_token:
            scheme, _, token = (request.headers.get("Authorization") or "").partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip(), self.grade_token):
                return HTTPStatus.FORBIDDEN, {"error": "grading requires the trial's grade token"}
        return HTTPStatus.OK, self.grade()

    def start_servers(self, *, api_host: str, api_port: int, grade_port: int) -> None:
        public = {("GET", "/status"): self._status, ("POST", "/oracle/recover"): self._oracle_recover}
        local = {("GET", "/status"): self._status, ("POST", "/grade"): self._grade_route}
        for host, port, routes in ((api_host, api_port, public), ("127.0.0.1", grade_port, local)):
            server = ThreadingHTTPServer((host, port), self._handler(routes))
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, name=f"harbor-api-{port}", daemon=True).start()
            self._servers.append(server)
            logger.info(f"[HARBOR] Listening on {host}:{server.server_address[1]}")

    def stop_servers(self) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()
        self._servers.clear()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--problem", default=os.environ.get(protocol.PROBLEM_ID_ENV))
    parser.add_argument("--advertise-host", default="127.0.0.1")
    parser.add_argument(
        "--steady-state-s",
        type=int,
        default=int(os.environ.get(protocol.STEADY_STATE_ENV) or 0),
        help="Seconds the application runs before the fault is injected",
    )
    parser.add_argument("--api-port", type=int, default=protocol.API_PORT)
    parser.add_argument("--grade-port", type=int, default=protocol.GRADE_PORT)
    parser.add_argument("--proxy-port", type=int, default=protocol.K8S_PROXY_PORT)
    parser.add_argument("--shared-dir", type=Path, default=Path(protocol.SHARED_DIR))
    parser.add_argument("--output-dir", type=Path, default=Path(protocol.BACKEND_OUTPUT_DIR))
    args = parser.parse_args(argv)
    if not args.problem:
        parser.error(f"--problem or {protocol.PROBLEM_ID_ENV} is required")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    args.output_dir.chmod(0o700)
    args.shared_dir.mkdir(parents=True, exist_ok=True)
    grade_token = secrets.token_urlsafe(32)
    _write_atomic(args.output_dir / Path(protocol.GRADE_TOKEN_PATH).name, grade_token + "\n", mode=0o600)
    # init_logger() writes its file under AGENT_LOGS_DIR.
    os.environ.setdefault("AGENT_LOGS_DIR", protocol.LOG_DIR)
    os.environ.setdefault("MCP_SERVER_PORT", "9954")
    os.environ["MCP_SERVER_URL"] = f"http://127.0.0.1:{os.environ['MCP_SERVER_PORT']}"

    from logger import init_logger

    init_logger()

    stop = threading.Event()

    def request_stop(signum, _frame):
        stop.set()
        # Deployment can take many minutes; do not make the container wait it out.
        if backend.state != protocol.STATE_READY:
            raise SystemExit(128 + signum)

    if args.problem == selftest.PROBLEM_ID:
        session = selftest.SelfTestSession(advertise_host=args.advertise_host, proxy_port=args.proxy_port)
    else:
        session = ConductorSession(
            args.problem,
            advertise_host=args.advertise_host,
            proxy_port=args.proxy_port,
            steady_state_s=args.steady_state_s,
        )
    backend = Backend(
        session,
        problem_id=args.problem,
        shared_dir=args.shared_dir,
        output_dir=args.output_dir,
        grade_token=grade_token,
    )
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)
    backend.set_state(protocol.STATE_STARTING)
    backend.start_servers(api_host="0.0.0.0", api_port=args.api_port, grade_port=args.grade_port)
    try:
        # Setup failures keep the process alive: the agent container reports
        # the failed state, and Harbor can still collect logs from this service.
        backend.setup()
        stop.wait()
    except Exception:
        traceback.print_exc()
        raise
    finally:
        backend.stop_servers()
        try:
            session.close()
        except Exception:
            logger.warning("[HARBOR] Backend cleanup failed", exc_info=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
