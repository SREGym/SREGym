"""Evaluation snapshots must describe the state the first agent stage receives."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from sregym.conductor import conductor as conductor_mod
from sregym.conductor.conductor import Conductor


@pytest.mark.parametrize("propagation", [0, 5])
def test_handover_capture_follows_propagation_and_precedes_submissions(monkeypatch, propagation):
    events = []
    conductor = Conductor.__new__(Conductor)
    # Set by the real _inject_fault, which these tests replace.
    conductor.fault_spec = {"fault_injected_at": 0.0}
    conductor.logger = logging.getLogger(__name__)
    conductor.phases = None
    conductor.config = SimpleNamespace(propagation_override_s=None, enable_noise=False)
    conductor.stage_sequence = [{"name": "diagnosis"}, {"name": "mitigation"}]
    conductor.fault_injected = False
    conductor._attempt_closed = False
    conductor._accepting_submissions = False

    def inject():
        events.append("inject")
        conductor.fault_injected = True

    async def sleep(seconds):
        events.append(("propagate", seconds))

    def capture():
        assert not conductor.waiting_for_agent
        assert not conductor._accepting_submissions
        events.append("capture")

    conductor._inject_fault = inject
    conductor.problem = SimpleNamespace(propagation_duration_s=propagation, capture_agent_handover=capture)
    monkeypatch.setattr(conductor_mod.asyncio, "sleep", sleep)

    asyncio.run(conductor._advance_to_next_stage())
    assert events == ["inject", *([("propagate", propagation)] if propagation else []), "capture"]
    assert conductor.waiting_for_agent and conductor._accepting_submissions
    assert conductor.submission_stage == "diagnosis"

    asyncio.run(conductor._advance_to_next_stage(1))
    assert events.count("capture") == 1
    assert conductor.submission_stage == "mitigation"


def test_handover_capture_error_does_not_open_submissions():
    conductor = Conductor.__new__(Conductor)
    # Set by the real _inject_fault, which these tests replace.
    conductor.fault_spec = {"fault_injected_at": 0.0}
    conductor.logger = logging.getLogger(__name__)
    conductor.phases = None
    conductor.config = SimpleNamespace(propagation_override_s=0, enable_noise=False)
    conductor.stage_sequence = [{"name": "mitigation"}]
    conductor.fault_injected = False
    conductor._accepting_submissions = False
    conductor._inject_fault = lambda: None

    def capture():
        raise RuntimeError("snapshot unavailable")

    conductor.problem = SimpleNamespace(capture_agent_handover=capture)
    with pytest.raises(RuntimeError, match="snapshot unavailable"):
        asyncio.run(conductor._advance_to_next_stage())
    assert not conductor.waiting_for_agent
    assert not conductor._accepting_submissions
