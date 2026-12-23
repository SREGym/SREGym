import asyncio
import concurrent.futures
import json
import logging
import subprocess
import sys
import threading
import time
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException

from sregym.conductor import conductor as conductor_module
from sregym.conductor import conductor_api
from sregym.conductor.conductor import (
    Conductor,
    EvaluationInProgress,
    SubmissionAttemptClosed,
    SubmissionAttemptMismatch,
)
from sregym.phases import read_ledger, summarize


def _conductor(diagnosis_evaluation=None, mitigation_evaluation=None) -> Conductor:
    conductor = Conductor.__new__(Conductor)
    conductor.logger = logging.getLogger("test.submission_lifecycle")
    conductor.config = SimpleNamespace(enable_noise=False)
    conductor.problem = None
    conductor._baseline_captured = False
    conductor.execution_start_time = time.time()
    conductor.agent_timeout_seconds = None
    conductor.agent_deadline_monotonic = None
    conductor.results = {}
    conductor.stage_sequence = [
        {
            "name": "diagnosis",
            "evaluation": diagnosis_evaluation or (lambda _solution: None),
        },
        {
            "name": "mitigation",
            "evaluation": mitigation_evaluation or (lambda _solution: None),
        },
    ]
    conductor.current_stage_index = 0
    conductor.submission_stage = "diagnosis"
    conductor.waiting_for_agent = True
    conductor._evaluating = False
    conductor._submit_future = None
    conductor._submission_lock = threading.RLock()
    conductor._pending_submission_stages = {}
    conductor._submission_generation = 1
    conductor._aborted_submission_generations = set()
    conductor._accepting_submissions = True
    conductor._attempt_closed = False

    async def advance(self, start_index=0):
        self.waiting_for_agent = False
        self.current_stage_index = start_index
        if start_index < len(self.stage_sequence):
            self.submission_stage = self.stage_sequence[start_index]["name"]
            self.waiting_for_agent = True
            self._accepting_submissions = not self._attempt_closed
        else:
            self.submission_stage = "done"
            self._accepting_submissions = False
            self._attempt_closed = True

    conductor._advance_to_next_stage = MethodType(advance, conductor)
    return conductor


@pytest.mark.parametrize(
    "deadline,timeout,remaining", [(None, None, None), (None, 180, 180), (1150, 180, 150), (999, 180, 0)]
)
def test_status_exposes_remaining_budget_without_changing_stage(monkeypatch, deadline, timeout, remaining):
    conductor = _conductor()
    conductor.agent_deadline_monotonic = deadline
    conductor.agent_timeout_seconds = timeout
    monkeypatch.setattr(conductor_api, "_conductor", conductor)
    monkeypatch.setattr(conductor_api.time, "monotonic", lambda: 1000)
    expected = {"stage": "diagnosis", "awaiting_submission": True}
    if remaining is not None:
        expected["agent_remaining_seconds"] = remaining
    assert asyncio.run(conductor_api.get_status()) == expected


def _wait_for_current_evaluation(conductor: Conductor) -> None:
    future = conductor._submit_future
    if future is not None:
        future.result(timeout=2)


def test_conductor_rejects_duplicate_submission_during_evaluation():
    gate = threading.Event()
    conductor = _conductor(diagnosis_evaluation=lambda _solution: gate.wait(2))

    async def run():
        response = await conductor.submit("diagnosis", expected_stage="diagnosis")
        assert response == {
            "status": "accepted",
            "message": "Submission received",
            "stage": "diagnosis",
        }
        with pytest.raises(EvaluationInProgress):
            await conductor.submit("duplicate", expected_stage="diagnosis")

    try:
        asyncio.run(run())
    finally:
        gate.set()
        _wait_for_current_evaluation(conductor)


def test_a_submission_under_evaluation_is_not_an_open_stage(monkeypatch):
    # The stage keeps its name while its submission is graded. A harness that
    # re-prompted its agent on the name alone would let the agent edit the
    # cluster underneath the oracle that is grading it.
    gate = threading.Event()
    conductor = _conductor(diagnosis_evaluation=lambda _solution: gate.wait(2))
    monkeypatch.setattr(conductor_api, "_conductor", conductor)
    assert conductor.awaiting_submission is True

    async def run():
        await conductor.submit("diagnosis", expected_stage="diagnosis")
        status = await conductor_api.get_status()
        assert status["stage"] == "diagnosis"
        assert status["awaiting_submission"] is False

    try:
        asyncio.run(run())
    finally:
        gate.set()
        _wait_for_current_evaluation(conductor)

    assert conductor.awaiting_submission is True, "the next stage is open again once grading is done"


def test_legacy_early_mitigation_waits_and_is_accepted_for_mitigation(monkeypatch):
    diagnosis_gate = threading.Event()
    mitigation_evaluated = threading.Event()

    def evaluate_diagnosis(solution):
        diagnosis_gate.wait(2)
        conductor.results["Diagnosis"] = {"success": True, "submission": solution}

    def evaluate_mitigation(_solution):
        conductor.results["Mitigation"] = {"success": True}
        mitigation_evaluated.set()

    conductor = _conductor(evaluate_diagnosis, evaluate_mitigation)
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def run():
        first = await conductor_api.submit_solution(
            conductor_api.SubmitRequest(stage="diagnosis", solution="diagnosis")
        )
        assert first["stage"] == "diagnosis"

        # No explicit stage emulates existing clients. The empty solution still
        # identifies this request as mitigation, so it cannot become a duplicate diagnosis.
        mitigation_request = asyncio.create_task(
            conductor_api.submit_solution(conductor_api.SubmitRequest(solution=""))
        )
        await asyncio.sleep(0.02)
        assert not mitigation_request.done()

        diagnosis_gate.set()
        second = await asyncio.wait_for(mitigation_request, timeout=2)
        assert second == {
            "status": "200",
            "message": "Submission received",
            "stage": "mitigation",
        }

    asyncio.run(run())
    _wait_for_current_evaluation(conductor)
    assert mitigation_evaluated.is_set()
    assert conductor.results["Diagnosis"]["submission"] == "diagnosis"
    assert conductor.results["Mitigation"]["success"] is True


@pytest.mark.parametrize("interrupt", [None, "close", "abort", "replace"])
def test_stage_start_is_recorded_before_mitigation_accepts_submissions(monkeypatch, tmp_path, interrupt):
    conductor = _conductor(lambda _: {"success": True}, lambda _: {"success": True})
    conductor.problem_id = "demo"
    path = tmp_path / "phases.jsonl"
    conductor.bind_phase_ledger(path)
    ledger = conductor.phases
    assert ledger is not None
    conductor._mark("stage:diagnosis", "start")
    monkeypatch.setattr(conductor_api, "_conductor", conductor)
    write_started = threading.Event()
    release_write = threading.Event()
    record = ledger.record

    def slow_record(phase, event, **fields):
        if (phase, event) == ("stage:mitigation", "start"):
            write_started.set()
            assert release_write.wait(5)
        record(phase, event, **fields)

    monkeypatch.setattr(ledger, "record", slow_record)

    async def run():
        await conductor.submit("diagnosis", expected_stage="diagnosis")
        diagnosis_future = conductor._submit_future
        assert diagnosis_future is not None
        mitigation_request = None
        try:
            assert await asyncio.to_thread(write_started.wait, 2)
            # A slow ledger write must not hold the submission lock or expose
            # mitigation before its start record is complete.
            assert conductor._submission_lock.acquire(timeout=1)
            try:
                assert conductor.submission_state() == ("diagnosis", True, 1)
            finally:
                conductor._submission_lock.release()
            if interrupt in {"abort", "replace"}:
                conductor.abandon_submission_work()
                if interrupt == "replace":
                    conductor._submission_generation += 1
                    conductor.submission_stage = "setup"
                    conductor.bind_phase_ledger(tmp_path / "next-attempt.jsonl")
            else:
                mitigation_request = asyncio.create_task(
                    conductor_api.submit_solution(conductor_api.SubmitRequest(stage="mitigation", solution=""))
                )
                await asyncio.sleep(0)
                assert not mitigation_request.done()
                assert conductor._pending_submission_stages == {(1, "mitigation"): 1}
                if interrupt == "close":
                    assert conductor.close_submissions() is True
        finally:
            release_write.set()
            await asyncio.to_thread(diagnosis_future.result, 2)
        if mitigation_request is not None:
            response = await asyncio.wait_for(mitigation_request, timeout=2)
            assert response["stage"] == "mitigation"
            await conductor.wait_for_submission_work(timeout=2)

    asyncio.run(run())
    records = read_ledger(path)
    assert [r["event"] for r in records if r["phase"] == "stage:mitigation"] == ["start", "end"]
    summary = summarize(records)
    assert "stage:mitigation#2" not in summary
    assert summary["stage:mitigation"]["duration_s"] is not None
    if interrupt in {"abort", "replace"}:
        assert summary["stage:mitigation"]["outcome"] == "aborted"
        assert conductor.submission_stage == ("setup" if interrupt == "replace" else "aborted")
        assert "Mitigation" not in conductor.results
        assert not (tmp_path / "next-attempt.jsonl").exists()
    else:
        assert summary["stage:mitigation"]["outcome"] == "submitted"
        assert conductor.results["Mitigation"]["success"] is True
        assert conductor.submission_stage == "done"


def test_registered_early_mitigation_survives_atomic_agent_exit_close(monkeypatch):
    diagnosis_gate = threading.Event()

    def evaluate_diagnosis(solution):
        diagnosis_gate.wait(2)
        conductor.results["Diagnosis"] = {"success": True, "submission": solution}

    def evaluate_mitigation(_solution):
        conductor.results["Mitigation"] = {"success": True}

    conductor = _conductor(evaluate_diagnosis, evaluate_mitigation)
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def run():
        await conductor_api.submit_solution(conductor_api.SubmitRequest(stage="diagnosis", solution="diagnosis"))
        mitigation_request = asyncio.create_task(
            conductor_api.submit_solution(conductor_api.SubmitRequest(stage="mitigation", solution=""))
        )
        await asyncio.sleep(0.02)
        assert conductor.close_submissions() is True

        diagnosis_gate.set()
        mitigation = await asyncio.wait_for(mitigation_request, timeout=2)
        assert mitigation["stage"] == "mitigation"
        await conductor.wait_for_submission_work(timeout=2)

    asyncio.run(run())
    assert conductor.results["Diagnosis"]["success"] is True
    assert conductor.results["Mitigation"]["success"] is True
    assert conductor.submission_stage == "done"


def test_close_rejects_requests_that_arrive_after_agent_exit(monkeypatch):
    conductor = _conductor()
    monkeypatch.setattr(conductor_api, "_conductor", conductor)
    assert conductor.close_submissions() is False
    with pytest.raises(SubmissionAttemptClosed):
        conductor.register_pending_submission("diagnosis")

    async def run():
        transport = httpx.ASGITransport(app=conductor_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/submit",
                json={"stage": "diagnosis", "solution": "late diagnosis"},
            )
            assert response.status_code == 409

    asyncio.run(run())
    assert conductor._submit_future is None


def test_closed_incomplete_attempt_does_not_claim_all_stages_were_graded(monkeypatch):
    conductor = _conductor()
    conductor.record_incomplete_attempt("agent_exited_before_all_stages_completed")
    conductor.submission_stage = "done"
    conductor.close_submissions()
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def run():
        transport = httpx.ASGITransport(app=conductor_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            status = await client.get("/status")
            late = await client.post("/submit", json={"stage": "mitigation", "solution": ""})
            # A closed attempt owes nothing: a harness must not re-prompt here.
            assert status.json() == {"stage": "done", "awaiting_submission": False}
            assert late.status_code == 409
            assert "no longer accepts" in late.json()["detail"]

    asyncio.run(run())


def test_old_attempt_generation_cannot_submit_to_new_attempt():
    conductor = _conductor()
    old_generation = conductor.register_pending_submission("diagnosis")
    conductor.close_submissions()
    with conductor._submission_lock:
        conductor._submission_generation += 1
        conductor._attempt_closed = False
        conductor._accepting_submissions = True

    async def run():
        with pytest.raises(SubmissionAttemptMismatch):
            await conductor.submit(
                "old attempt",
                expected_stage="diagnosis",
                expected_generation=old_generation,
            )

    try:
        asyncio.run(run())
    finally:
        conductor.unregister_pending_submission("diagnosis", old_generation)


def test_duplicate_diagnosis_never_becomes_mitigation(monkeypatch):
    diagnosis_gate = threading.Event()
    conductor = _conductor(diagnosis_evaluation=lambda _solution: diagnosis_gate.wait(2))
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def run():
        await conductor_api.submit_solution(conductor_api.SubmitRequest(stage="diagnosis", solution="diagnosis"))
        with pytest.raises(HTTPException) as exc_info:
            await conductor_api.submit_solution(conductor_api.SubmitRequest(solution="duplicate diagnosis"))
        assert exc_info.value.status_code == 409

    try:
        asyncio.run(run())
    finally:
        diagnosis_gate.set()
        _wait_for_current_evaluation(conductor)

    assert conductor.submission_stage == "mitigation"
    assert "Mitigation" not in conductor.results


def test_mcp_reports_the_stage_that_accepted_the_submission(monkeypatch):
    conductor = _conductor()
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    response = asyncio.run(conductor_api.submit_via_conductor.fn("diagnosis", stage="diagnosis"))

    assert response == {
        "status": "200",
        "text": "Submission received",
        "stage": "diagnosis",
    }
    _wait_for_current_evaluation(conductor)


def test_legacy_nonempty_mitigation_uses_current_stage(monkeypatch):
    conductor = _conductor()
    conductor.current_stage_index = 1
    conductor.submission_stage = "mitigation"
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    response = asyncio.run(conductor_api.submit_solution(conductor_api.SubmitRequest(solution="fixed and verified")))

    assert response["stage"] == "mitigation"
    _wait_for_current_evaluation(conductor)


def test_legacy_empty_diagnosis_uses_idle_current_stage(monkeypatch):
    conductor = _conductor()
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    response = asyncio.run(conductor_api.submit_solution(conductor_api.SubmitRequest(solution="")))

    assert response["stage"] == "diagnosis"
    _wait_for_current_evaluation(conductor)


def test_http_api_waits_for_early_mitigation_and_rejects_duplicate_diagnosis(monkeypatch):
    diagnosis_gate = threading.Event()

    def evaluate_diagnosis(solution):
        diagnosis_gate.wait(2)
        conductor.results["Diagnosis"] = {"success": True, "submission": solution}

    def evaluate_mitigation(_solution):
        conductor.results["Mitigation"] = {"success": True}

    conductor = _conductor(evaluate_diagnosis, evaluate_mitigation)
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def run():
        transport = httpx.ASGITransport(app=conductor_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            diagnosis = await client.post(
                "/submit",
                json={"stage": "diagnosis", "solution": "diagnosis"},
            )
            assert diagnosis.status_code == 200
            assert diagnosis.json()["stage"] == "diagnosis"

            mitigation_request = asyncio.create_task(
                client.post(
                    "/submit",
                    json={"stage": "mitigation", "solution": ""},
                )
            )
            await asyncio.sleep(0.02)
            assert not mitigation_request.done()
            assert conductor._pending_submission_stages == {(1, "mitigation"): 1}

            duplicate = await client.post(
                "/submit",
                json={"stage": "diagnosis", "solution": "duplicate"},
            )
            assert duplicate.status_code == 409

            diagnosis_gate.set()
            await conductor.wait_for_submission_work(timeout=2)
            mitigation = await asyncio.wait_for(mitigation_request, timeout=2)
            assert mitigation.status_code == 200
            assert mitigation.json()["stage"] == "mitigation"

    try:
        asyncio.run(run())
    finally:
        diagnosis_gate.set()
        _wait_for_current_evaluation(conductor)

    assert conductor.results["Diagnosis"]["submission"] == "diagnosis"
    assert conductor.results["Mitigation"]["success"] is True


def test_early_mitigation_is_rejected_when_diagnosis_was_not_submitted(monkeypatch):
    conductor = _conductor()
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def run():
        transport = httpx.ASGITransport(app=conductor_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/submit",
                json={"stage": "mitigation", "solution": ""},
            )
            assert response.status_code == 409

    asyncio.run(run())
    assert conductor._pending_submission_stages == {}
    assert conductor.submission_stage == "diagnosis"


@pytest.mark.parametrize("stage", [None, "setup"])
def test_submission_before_an_agent_stage_is_rejected_without_leaking(monkeypatch, stage):
    conductor = _conductor()
    conductor.submission_stage = stage
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def run():
        transport = httpx.ASGITransport(app=conductor_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/submit",
                json={"stage": "diagnosis", "solution": "diagnosis"},
            )
            assert response.status_code == 409

    asyncio.run(run())
    assert conductor._pending_submission_stages == {}


def test_api_cannot_observe_a_partial_stage_transition(monkeypatch):
    conductor = _conductor()
    conductor.waiting_for_agent = False
    conductor._evaluating = True
    monkeypatch.setattr(conductor_api, "_conductor", conductor)
    transition_started = threading.Event()

    def finish_diagnosis():
        with conductor._submission_lock:
            conductor._evaluating = False
            transition_started.set()
            time.sleep(0.05)
            conductor.current_stage_index = 1
            conductor.submission_stage = "mitigation"
            conductor.waiting_for_agent = True

    transition = threading.Thread(target=finish_diagnosis)
    transition.start()
    assert transition_started.wait(1)

    async def run():
        response = await conductor_api.submit_solution(conductor_api.SubmitRequest(stage="mitigation", solution=""))
        assert response["stage"] == "mitigation"

    asyncio.run(run())
    transition.join(timeout=1)
    _wait_for_current_evaluation(conductor)


def test_submission_wait_propagates_a_completed_evaluation_failure():
    conductor = _conductor()
    future = concurrent.futures.Future()
    future.set_exception(RuntimeError("cleanup failed"))
    conductor._submit_future = future

    with pytest.raises(RuntimeError, match="cleanup failed"):
        asyncio.run(conductor.wait_for_submission_work(timeout=1))
    assert conductor._submit_future is None


def test_submission_wait_times_out_while_a_request_remains_pending():
    conductor = _conductor()
    generation = conductor.register_pending_submission("mitigation")

    try:
        with pytest.raises(TimeoutError):
            asyncio.run(conductor.wait_for_submission_work(timeout=0.01))
    finally:
        conductor.unregister_pending_submission("mitigation", generation)


def test_abandoned_evaluator_cannot_publish_or_advance_late_result():
    gate = threading.Event()

    def evaluate(_solution):
        gate.wait(2)
        return {"success": True}

    conductor = _conductor(diagnosis_evaluation=evaluate)

    async def run():
        await conductor.submit("diagnosis", expected_stage="diagnosis")
        old_future = conductor._submit_future
        assert old_future is not None
        with pytest.raises(TimeoutError):
            await conductor.wait_for_submission_evaluations(timeout=0.01)
        conductor.abandon_submission_work()
        gate.set()
        old_future.result(timeout=2)

    asyncio.run(run())
    assert conductor.submission_stage == "aborted"
    assert "Diagnosis" not in conductor.results
    assert conductor._submit_future is None


def test_evaluation_wait_times_out_while_a_request_remains_pending():
    conductor = _conductor()
    generation = conductor.register_pending_submission("mitigation")

    try:
        with pytest.raises(TimeoutError):
            asyncio.run(conductor.wait_for_submission_evaluations(timeout=0.01))
    finally:
        conductor.unregister_pending_submission("mitigation", generation)


def test_each_queued_stage_evaluation_gets_its_own_deadline(monkeypatch):
    diagnosis_started = threading.Event()
    release_diagnosis = threading.Event()
    mitigation_started = threading.Event()
    release_mitigation = threading.Event()

    def evaluate_diagnosis(_solution):
        diagnosis_started.set()
        release_diagnosis.wait(2)
        return {"success": True}

    def evaluate_mitigation(_solution):
        mitigation_started.set()
        release_mitigation.wait(2)
        return {"success": True}

    conductor = _conductor(evaluate_diagnosis, evaluate_mitigation)
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    async def release_after_start(started, release):
        while not started.is_set():
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.12)
        release.set()

    async def wait_for_pending_request():
        while not conductor._pending_submission_stages:
            await asyncio.sleep(0.005)

    async def run():
        transport = httpx.ASGITransport(app=conductor_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            diagnosis_response = await client.post(
                "/submit",
                json={"stage": "diagnosis", "solution": "diagnosis"},
            )
            assert diagnosis_response.status_code == 200

            mitigation_request = asyncio.create_task(
                client.post(
                    "/submit",
                    json={"stage": "mitigation", "solution": ""},
                )
            )
            await asyncio.wait_for(wait_for_pending_request(), timeout=1)
            conductor.close_submissions()

            diagnosis_release = asyncio.create_task(release_after_start(diagnosis_started, release_diagnosis))
            mitigation_release = asyncio.create_task(release_after_start(mitigation_started, release_mitigation))
            started_at = time.monotonic()
            await conductor.wait_for_submission_evaluations(timeout=0.2)
            elapsed = time.monotonic() - started_at

            mitigation_response = await mitigation_request
            await diagnosis_release
            await mitigation_release
            await conductor.wait_for_submission_work(timeout=1)
            return elapsed, mitigation_response

    elapsed, mitigation_response = asyncio.run(run())

    assert elapsed > 0.2
    assert mitigation_response.status_code == 200
    assert mitigation_response.json()["stage"] == "mitigation"
    assert conductor.results["Diagnosis"]["success"] is True
    assert conductor.results["Mitigation"]["success"] is True
    assert conductor.submission_stage == "done"


def test_evaluation_and_cleanup_have_separate_deadlines():
    evaluation_started = threading.Event()
    release_evaluation = threading.Event()
    cleanup_started = threading.Event()
    release_cleanup = threading.Event()

    def evaluate_mitigation(_solution):
        evaluation_started.set()
        release_evaluation.wait(2)
        return {"success": True}

    def recover_fault():
        cleanup_started.set()
        release_cleanup.wait(2)

    conductor = _conductor()
    conductor.stage_sequence = [{"name": "mitigation", "evaluation": evaluate_mitigation}]
    conductor.current_stage_index = 0
    conductor.submission_stage = "mitigation"
    conductor.problem = SimpleNamespace(
        recover_fault=recover_fault,
        app=SimpleNamespace(cleanup=lambda: None),
    )

    async def release_after(delay, event):
        await asyncio.sleep(delay)
        event.set()

    async def run():
        started_at = time.monotonic()
        await conductor.submit("", expected_stage="mitigation")
        assert evaluation_started.wait(1)

        evaluation_release = asyncio.create_task(release_after(0.12, release_evaluation))
        await conductor.wait_for_submission_evaluations(timeout=0.2)
        await evaluation_release

        assert conductor.submission_stage == "tearing_down"
        assert cleanup_started.wait(1)
        cleanup_future = conductor.finish_problem_in_background()
        assert cleanup_future is conductor._submit_future

        cleanup_release = asyncio.create_task(release_after(0.12, release_cleanup))
        await conductor.wait_for_submission_work(timeout=0.2)
        await cleanup_release
        return time.monotonic() - started_at

    elapsed = asyncio.run(run())

    assert elapsed > 0.2
    assert conductor.results["Mitigation"]["success"] is True
    assert conductor.missing_submission_stages() == []
    assert conductor.submission_stage == "done"
    assert conductor._submit_future is None


def test_oracle_budget_is_bound_to_accepted_stage():
    gate = threading.Event()
    conductor = _conductor(mitigation_evaluation=lambda _: gate.wait(2))
    conductor.current_stage_index = 1
    conductor.submission_stage = "mitigation"
    conductor.problem = SimpleNamespace(
        mitigation_oracle=SimpleNamespace(evaluation_timeout_seconds=0.3),
        recover_fault=lambda: None,
        app=SimpleNamespace(cleanup=lambda: None),
    )

    async def run():
        await conductor.submit("", expected_stage="mitigation")
        # A later stage/configuration change must not rewrite the accepted budget.
        conductor.problem.mitigation_oracle.evaluation_timeout_seconds = 0.01

        async def release():
            await asyncio.sleep(0.1)
            gate.set()

        task = asyncio.create_task(release())
        await conductor.wait_for_submission_evaluations(timeout=0.02)
        await task
        await conductor.wait_for_submission_work(timeout=1)

    try:
        asyncio.run(run())
    finally:
        gate.set()
        _wait_for_current_evaluation(conductor)
    assert conductor.submission_stage == "done"


def test_the_oracle_budget_is_granted_on_top_of_the_drain_margin():
    """A stage gets the oracle's declared budget *plus* the drain, as Harbor
    provisions it (``max(900, oracle + 300)`` in harbor/adapter.py).

    ``max(drain, oracle)`` fired at the oracle's own declared deadline, so the
    drain the stage still needs came out of the oracle's budget and the margin
    was unreachable. An evaluation cut short drops the trial rather than failing
    it, and the expensive path through an oracle is usually the repaired one --
    so the bias runs toward dropping trials that deserved to pass.
    """
    gate = threading.Event()
    conductor = _conductor(mitigation_evaluation=lambda _: gate.wait(5))
    conductor.current_stage_index = 1
    conductor.submission_stage = "mitigation"
    conductor.problem = SimpleNamespace(
        mitigation_oracle=SimpleNamespace(evaluation_timeout_seconds=1.0),
        recover_fault=lambda: None,
        app=SimpleNamespace(cleanup=lambda: None),
    )

    async def run():
        await conductor.submit("", expected_stage="mitigation")

        async def release():
            # Past the oracle's own 1.0s budget, inside 1.0 + 0.5.
            await asyncio.sleep(1.2)
            gate.set()

        task = asyncio.create_task(release())
        await conductor.wait_for_submission_evaluations(timeout=0.5)
        await task
        await conductor.wait_for_submission_work(timeout=2)

    try:
        asyncio.run(run())
    finally:
        gate.set()
        _wait_for_current_evaluation(conductor)
    assert conductor.submission_stage == "done"


@pytest.mark.parametrize("budget", [None, -1, 0, float("inf"), float("nan"), "300", True])
def test_unspecified_or_invalid_oracle_budget_preserves_default_deadline(budget):
    gate = threading.Event()
    conductor = _conductor(diagnosis_evaluation=lambda _: gate.wait(2))
    conductor.problem = SimpleNamespace(diagnosis_oracle=SimpleNamespace(evaluation_timeout_seconds=budget))

    async def run():
        await conductor.submit("diagnosis", expected_stage="diagnosis")
        with pytest.raises(TimeoutError):
            await conductor.wait_for_submission_evaluations(timeout=0.01)

    try:
        asyncio.run(run())
    finally:
        gate.set()
        _wait_for_current_evaluation(conductor)


def test_mitigation_budget_does_not_extend_diagnosis():
    gate = threading.Event()
    conductor = _conductor(diagnosis_evaluation=lambda _: gate.wait(2))
    conductor.problem = SimpleNamespace(mitigation_oracle=SimpleNamespace(evaluation_timeout_seconds=10))

    async def run():
        await conductor.submit("diagnosis", expected_stage="diagnosis")
        with pytest.raises(TimeoutError):
            await conductor.wait_for_submission_evaluations(timeout=0.01)

    try:
        asyncio.run(run())
    finally:
        gate.set()
        _wait_for_current_evaluation(conductor)


def test_abandoned_conductor_cannot_start_an_overlapping_attempt():
    conductor = _conductor()
    conductor.problem_id = "next-problem"
    conductor.abandon_submission_work()

    with pytest.raises(RuntimeError, match="cannot be reused"):
        asyncio.run(conductor.start_problem())


def test_worker_base_exception_becomes_controlled_evaluation_failure():
    conductor = _conductor(diagnosis_evaluation=lambda _solution: sys.exit("oracle exited"))

    async def run():
        await conductor.submit("diagnosis", expected_stage="diagnosis")
        with pytest.raises(RuntimeError, match="Evaluator terminated with SystemExit"):
            await conductor.wait_for_submission_work(timeout=1)

    asyncio.run(run())
    assert conductor._submit_future is None


def test_late_noise_restart_is_stopped_after_attempt_is_abandoned(monkeypatch):
    start_entered = threading.Event()
    release_start = threading.Event()

    class FakeNoiseManager:
        def __init__(self):
            self.running = False
            self.stages: list[str] = []

        def start(self):
            start_entered.set()
            release_start.wait(2)
            self.running = True

        def stop(self):
            self.running = False

        def set_stage(self, stage):
            self.stages.append(stage)

    noise = FakeNoiseManager()
    conductor = _conductor(diagnosis_evaluation=lambda _solution: {"success": True})
    conductor.config.enable_noise = True
    monkeypatch.setattr(conductor_module, "get_noise_manager", lambda: noise)

    worker = threading.Thread(
        target=conductor._submit_evaluate_and_advance,
        args=("diagnosis", conductor.stage_sequence[0], 1),
    )
    worker.start()
    assert start_entered.wait(1)
    conductor.abandon_submission_work()
    noise.stop()  # Emulate the driver's global shutdown after abandonment.
    release_start.set()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert noise.running is False
    assert noise.stages == []
    assert conductor.submission_stage == "aborted"


@pytest.mark.parametrize("failure", [TimeoutError("noise stop timed out"), RuntimeError("noise cleanup failed")])
def test_noise_stop_failure_prevents_grading(monkeypatch, failure):
    evaluate = Mock(return_value={"success": True})
    conductor = _conductor(diagnosis_evaluation=evaluate)
    conductor.config.enable_noise = True
    noise = Mock()
    noise.stop.side_effect = failure
    monkeypatch.setattr(conductor_module, "get_noise_manager", lambda: noise)

    async def run():
        await conductor.submit("diagnosis", expected_stage="diagnosis")
        with pytest.raises(type(failure), match=str(failure)):
            await conductor.wait_for_submission_evaluations(timeout=1)

    asyncio.run(run())
    evaluate.assert_not_called()
    noise.start.assert_not_called()
    assert conductor.results == {}
    assert conductor.current_stage_index == 0


def test_noise_stop_failure_prevents_cluster_cleanup(monkeypatch):
    conductor = _conductor()
    conductor.config.enable_noise = True
    conductor.problem = Mock()
    conductor.cluster_state = Mock()
    conductor.cluster_state.reconcile_to_baseline.return_value = {}
    conductor._baseline_captured = True
    noise = Mock()
    noise.stop.side_effect = TimeoutError("noise stop timed out")
    monkeypatch.setattr(conductor_module, "get_noise_manager", lambda: noise)

    async def run():
        conductor.finish_problem_in_background()
        with pytest.raises(TimeoutError, match="noise stop timed out"):
            await conductor.wait_for_submission_work(timeout=1)

    asyncio.run(run())
    conductor.problem.recover_fault.assert_not_called()
    conductor.problem.app.cleanup.assert_not_called()
    conductor.cluster_state.reconcile_to_baseline.assert_not_called()
    assert conductor.submission_stage != "done"


def test_incomplete_attempt_records_missing_stages_and_agent_exit():
    conductor = _conductor()
    conductor.results["Diagnosis"] = {"success": True}
    conductor.submission_stage = "mitigation"

    conductor.record_incomplete_attempt(
        "agent_exited_before_all_stages_completed",
        agent_return_code=0,
    )

    assert conductor.finalize_attempt_status() == "incomplete"
    assert conductor.results["incomplete_stage"] == "mitigation"
    assert conductor.results["missing_stages"] == "mitigation"
    assert conductor.results["agent_return_code"] == 0


def test_agent_exit_during_diagnosis_records_both_missing_stages():
    conductor = _conductor()

    conductor.record_incomplete_attempt(
        "agent_exited_before_all_stages_completed",
        agent_return_code=1,
    )

    assert conductor.finalize_attempt_status() == "incomplete"
    assert conductor.results["incomplete_stage"] == "diagnosis"
    assert conductor.results["missing_stages"] == "diagnosis,mitigation"
    assert conductor.results["agent_return_code"] == 1


def test_final_status_fails_safe_when_a_stage_result_is_missing():
    conductor = _conductor()
    conductor.results["Diagnosis"] = {"success": True}
    conductor.submission_stage = "done"

    assert conductor.finalize_attempt_status() == "incomplete"
    assert conductor.results["incomplete_reason"] == "missing_stage_results"
    assert conductor.results["incomplete_stage"] == "mitigation"


def test_final_status_is_complete_only_when_every_stage_has_a_result():
    conductor = _conductor()
    conductor.results["Diagnosis"] = {"success": True}
    conductor.results["Mitigation"] = {"success": False}

    assert conductor.finalize_attempt_status() == "complete"
    assert conductor.results["run_status"] == "complete"


@pytest.mark.parametrize("unscored", [("diagnosis",), ("mitigation",), ("diagnosis", "mitigation")])
def test_submitted_but_unscored_stages_make_attempt_incomplete(unscored):
    conductor = _conductor()
    conductor.submission_stage = "done"
    for stage in ("diagnosis", "mitigation"):
        conductor.results[stage.capitalize()] = {"success": None if stage in unscored else True}

    assert conductor.missing_submission_stages() == []
    assert conductor.finalize_attempt_status() == "incomplete"
    assert conductor.results["incomplete_reason"] == "unscored_stage_results"
    assert conductor.results["incomplete_stage"] == unscored[0]
    assert conductor.results["unscored_stages"] == ",".join(unscored)
    assert conductor.results["missing_stages"] == ""


@pytest.mark.parametrize("stage", ["diagnosis", "mitigation"])
@pytest.mark.parametrize("success", [True, False])
def test_final_status_preserves_scored_single_stage_runs(stage, success):
    conductor = _conductor()
    conductor.stage_sequence = [{"name": stage}]
    conductor.results[stage.capitalize()] = {"success": success}

    assert conductor.finalize_attempt_status() == "complete"


def test_cleanup_failure_makes_a_fully_graded_attempt_incomplete():
    conductor = _conductor()
    conductor.results["Diagnosis"] = {"success": True}
    conductor.results["Mitigation"] = {"success": True}
    conductor.results["cleanup_failed"] = True

    assert conductor.finalize_attempt_status() == "incomplete"
    assert conductor.results["incomplete_reason"] == "cleanup_failed"


def test_cleanup_continues_after_recovery_error_and_reaches_terminal_state():
    conductor = _conductor()
    app_cleaned = threading.Event()

    def recover_fault():
        raise RuntimeError("recovery failed")

    conductor.problem = SimpleNamespace(
        recover_fault=recover_fault,
        app=SimpleNamespace(cleanup=app_cleaned.set),
    )
    conductor._baseline_captured = False
    conductor.submission_stage = "tearing_down"

    conductor._cleanup_sync()

    assert app_cleaned.is_set()
    assert conductor.submission_stage == "done"
    assert conductor.results["cleanup_failed"] is True
    assert "recover_fault: RuntimeError: recovery failed" in conductor.results["cleanup_error"]


@pytest.mark.parametrize(
    "success,cleanup_ok,lost_delete_reply",
    [(None, True, False), (True, True, False), (False, True, True), (True, False, False)],
)
def test_airport_meal_disposal_uses_stock_budget_and_preserves_results(
    monkeypatch, success, cleanup_ok, lost_delete_reply
):
    import main as runner
    from sregym.conductor.problems.airport_meal_clearing import AirportMealClearing
    from sregym.service.apps import persistent
    from sregym.service.apps.airport_meals.application import AirportMealClearingApplication

    now = 0
    reads = 0
    snapshots = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def kubectl(*args, timeout):
        nonlocal reads
        assert 0 < timeout <= 15
        if args == ("get", "pv", "-o", "json"):
            reads += 1
            if reads == 1:
                raise subprocess.TimeoutExpired(args, timeout)
            volumes = [
                {
                    "metadata": {"name": name},
                    "spec": {"claimRef": claim, "persistentVolumeReclaimPolicy": policy},
                }
                for name, claim, policy in (
                    ("meal-volume", {"namespace": "airport-meals"}, "Delete"),
                    ("retained", {"namespace": "airport-meals"}, "Retain"),
                    ("unrelated", {"namespace": "other"}, "Delete"),
                    ("unbound", None, "Delete"),
                )
            ]
            return json.dumps({"items": volumes})
        if args[0] == "delete":
            assert args == ("delete", "namespace", "airport-meals", "--ignore-not-found", "--wait=false")
            if lost_delete_reply:
                raise subprocess.TimeoutExpired(args, timeout)
            return ""
        assert args[0] == "get" and args[-3:] == ("--ignore-not-found", "-o", "name")
        targets = set(args[1:-3])
        snapshots.append((now, targets))
        assert targets <= {"namespace/airport-meals", "persistentvolume/meal-volume"}
        if len(snapshots) == 1:
            raise subprocess.CalledProcessError(1, args, stderr="temporarily unavailable")
        if now <= 200:
            return "namespace/airport-meals\npersistentvolume/meal-volume\n"
        return "persistentvolume/meal-volume\n" if now <= 400 or not cleanup_ok else ""

    monkeypatch.setenv("SREGYM_CLEANUP_DRAIN_TIMEOUT_S", "600")
    monkeypatch.setattr(persistent, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    conductor = _conductor()
    conductor.submission_stage = "setup" if success is None else "mitigation"
    conductor.results = {} if success is None else {"Mitigation": {"success": success}}
    conductor._baseline_captured = True
    conductor.phases = None
    app = AirportMealClearingApplication.__new__(AirportMealClearingApplication)
    app.namespace = "airport-meals"
    app.command = Mock(side_effect=kubectl)
    problem = AirportMealClearing.__new__(AirportMealClearing)
    problem.app = app
    problem.recover_fault = Mock(side_effect=AssertionError("disposal ran the reference recovery"))
    conductor.problem = problem
    conductor.cluster_state = Mock()
    reconciled_at = []
    conductor.cluster_state.reconcile_to_baseline.side_effect = lambda: reconciled_at.append(now) or {}
    assert runner.problem_cleanup_timeout(conductor) == runner.CLEANUP_DRAIN_TIMEOUT_SECONDS

    if success is None:
        runner.cleanup_interrupted_problem(conductor)
    else:
        conductor.finish_problem_in_background().result(timeout=runner.problem_cleanup_timeout(conductor))

    problem.recover_fault.assert_not_called()
    assert [call.args[0] for call in app.command.call_args_list[:4]] == ["get", "get", "delete", "get"]
    assert sum(call.args[0] == "delete" for call in app.command.call_args_list) == 1
    assert snapshots[0][1] == {"namespace/airport-meals", "persistentvolume/meal-volume"}
    assert snapshots[-1][1] == {"persistentvolume/meal-volume"}
    expected = {} if success is None else {"Mitigation": {"success": success}}
    if cleanup_ok:
        conductor.cluster_state.reconcile_to_baseline.assert_called_once_with()
        assert len(reconciled_at) == 1 and 400 < reconciled_at[0] < 600
        assert conductor.results == expected
    else:
        conductor.cluster_state.reconcile_to_baseline.assert_not_called()
        assert now == 600
        assert conductor.results["Mitigation"] == expected["Mitigation"]
        assert conductor.results["cleanup_failed"] is True
        assert "Disposal unconfirmed for persistentvolume/meal-volume" in conductor.results["cleanup_error"]
    assert conductor.submission_stage == "done"


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_retry_storm_trigger_cleanup_reaches_the_conductor(monkeypatch, cleanup_fails):
    from sregym.conductor.problems import load_spike_rpc_retry_storm as problem_module

    problem = problem_module.LoadSpikeRPCRetryStorm.__new__(problem_module.LoadSpikeRPCRetryStorm)
    problem.namespace = "blueprint-hotel-reservation"
    problem.faulty_service = "rpc"
    problem.app = SimpleNamespace(cleanup=Mock())
    cleanup = Mock(side_effect=RuntimeError("stress cleanup failed") if cleanup_fails else None)
    problem.wrk = SimpleNamespace(cleanup_cpu_stress=cleanup)
    monkeypatch.setattr(problem_module, "VirtualizationFaultInjector", Mock())
    conductor = _conductor()
    conductor.problem = problem
    conductor._baseline_captured = True
    conductor.cluster_state = Mock()
    conductor.cluster_state.reconcile_to_baseline.return_value = {}

    conductor._cleanup_sync()

    cleanup.assert_called_once_with(wait=True)
    problem.app.cleanup.assert_called_once_with()
    conductor.cluster_state.reconcile_to_baseline.assert_called_once_with()
    assert conductor.results.get("cleanup_failed", False) is cleanup_fails
    if cleanup_fails:
        assert "stress cleanup failed" in conductor.results["cleanup_error"]


def test_abandoned_cleanup_does_not_run_later_cleanup_phases():
    conductor = _conductor()
    recovery_started = threading.Event()
    release_recovery = threading.Event()
    app_cleanup_ran = threading.Event()
    reconcile_ran = threading.Event()

    def recover_fault():
        recovery_started.set()
        release_recovery.wait(2)

    conductor.problem = SimpleNamespace(
        recover_fault=recover_fault,
        app=SimpleNamespace(cleanup=app_cleanup_ran.set),
    )
    conductor._baseline_captured = True
    conductor.cluster_state = SimpleNamespace(reconcile_to_baseline=lambda: reconcile_ran.set() or {})
    conductor.submission_stage = "tearing_down"

    cleanup = threading.Thread(target=conductor._cleanup_sync, args=(1,))
    cleanup.start()
    assert recovery_started.wait(1)
    conductor.abandon_submission_work()
    release_recovery.set()
    cleanup.join(timeout=2)

    assert not cleanup.is_alive()
    assert not app_cleanup_ran.is_set()
    assert not reconcile_ran.is_set()
    assert conductor.submission_stage == "aborted"


def test_background_safety_cleanup_can_be_bounded_and_abandoned():
    conductor = _conductor()
    recovery_started = threading.Event()
    release_recovery = threading.Event()
    app_cleanup_ran = threading.Event()

    def recover_fault():
        recovery_started.set()
        release_recovery.wait(2)

    conductor.problem = SimpleNamespace(
        recover_fault=recover_fault,
        app=SimpleNamespace(cleanup=app_cleanup_ran.set),
    )

    async def run():
        future = conductor.finish_problem_in_background()
        assert recovery_started.wait(1)
        with pytest.raises(TimeoutError):
            await conductor.wait_for_submission_work(timeout=0.01)
        conductor.abandon_submission_work()
        release_recovery.set()
        future.result(timeout=2)

    asyncio.run(run())
    assert not app_cleanup_ran.is_set()
    assert conductor.submission_stage == "aborted"
    assert conductor._submit_future is None


def test_orphaned_teardown_cannot_be_reported_as_successful_cleanup():
    conductor = _conductor()
    conductor.submission_stage = "tearing_down"
    conductor._submit_future = None

    with pytest.raises(RuntimeError, match="stopped unexpectedly"):
        conductor.finish_problem_in_background()


def test_no_stage_path_starts_bounded_background_cleanup():
    conductor = _conductor()
    recovery_started = threading.Event()
    release_recovery = threading.Event()

    def recover_fault():
        recovery_started.set()
        release_recovery.wait(2)

    conductor.problem = SimpleNamespace(
        recover_fault=recover_fault,
        app=SimpleNamespace(cleanup=lambda: None),
    )
    conductor.stage_sequence = []

    started_at = time.monotonic()
    asyncio.run(Conductor._advance_to_next_stage(conductor))
    elapsed = time.monotonic() - started_at

    assert elapsed < 0.2
    assert recovery_started.wait(1)
    future = conductor._submit_future
    assert future is not None
    conductor.abandon_submission_work()
    release_recovery.set()
    future.result(timeout=2)


def test_new_generation_uses_setup_state_before_early_setup_failure(monkeypatch):
    recovered = threading.Event()
    app_cleaned = threading.Event()
    new_problem = SimpleNamespace(
        recover_fault=recovered.set,
        app=SimpleNamespace(cleanup=app_cleaned.set),
    )
    conductor = _conductor()
    conductor.problem_id = "problem"
    conductor.submission_stage = "done"
    conductor.problems = SimpleNamespace(get_problem_instance=lambda _problem_id: new_problem)
    conductor.dependency_check = lambda _binaries: (_ for _ in ()).throw(RuntimeError("missing dependency"))
    monkeypatch.setattr(conductor_module, "DetectionOracle", lambda _problem: object())

    with pytest.raises(RuntimeError, match="missing dependency"):
        asyncio.run(conductor.start_problem())

    assert conductor.submission_stage == "setup"
    future = conductor.finish_problem_in_background()
    future.result(timeout=2)

    assert recovered.is_set()
    assert app_cleaned.is_set()
    assert conductor.submission_stage == "done"


def test_teardown_failure_stays_incomplete_even_when_stage_results_exist():
    conductor = _conductor()
    conductor.results["Diagnosis"] = {"success": True}
    conductor.results["Mitigation"] = {"success": True}
    conductor.submission_stage = "tearing_down"

    conductor.record_incomplete_attempt("evaluation_timeout_after_agent_exit", agent_return_code=0)

    assert conductor.finalize_attempt_status() == "incomplete"
    assert conductor.results["incomplete_stage"] == "tearing_down"
    assert conductor.results["missing_stages"] == ""
