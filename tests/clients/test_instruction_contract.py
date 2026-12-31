"""The native and Harbor instructions state one grading contract, and neither leaks the incident.

The same oracles grade both harnesses, so an obligation stated on one path and
omitted on the other is an obligation the agent is graded against without being
told. These tests pin the shared sentences, the per-problem obligation's route
from the application description into both rendered instructions, and the
control that neither instruction names the fault, the problem or the repair.
"""

from pathlib import Path

import pytest

from clients.claudecode.driver import build_instruction as claude_instruction
from clients.codex.driver import build_instruction as codex_instruction
from clients.harness.stages import GRADING_CONTRACT, ROOT_CAUSE_RULE
from clients.jev.config import MODEL_ENV
from sregym.harbor.adapter import ProblemInfo, SREGymAdapter

ROOT = Path(__file__).resolve().parents[2]
HARBOR_TEMPLATE = ROOT / "sregym/harbor/task-template/instruction.md"

#: A per-problem obligation in the shape a problem author writes one. It is
#: spelled out here rather than read from an application's metadata so the test
#: pins the route rather than today's wording of any one description.
STORE_POLICY = (
    "Store policy: confirmed orders are never cancelled, and every confirmed order, whether "
    "shipped or not, must end up paid in full by its original card payment."
)

NATIVE_BUILDERS = (codex_instruction, claude_instruction)


@pytest.fixture(autouse=True)
def _no_jev(monkeypatch):
    monkeypatch.delenv(MODEL_ENV, raising=False)


def _native(build, **app_info) -> str:
    return build({"app_name": "Test App", "namespace": "test", **app_info})


def _harbor(tmp_path, **overrides) -> str:
    values = {
        "problem_id": "wrong_service_selector_hotel_reservation",
        "app_name": "Hotel Reservation",
        "app_description": "A hotel reservation application.",
        "namespaces": ["hotel-reservation"],
    }
    task_dir = SREGymAdapter(tmp_path).generate_task(ProblemInfo(**(values | overrides)))
    return (task_dir / "instruction.md").read_text()


@pytest.mark.parametrize("build", NATIVE_BUILDERS)
@pytest.mark.parametrize("stages", [["mitigation"], ["diagnosis", "mitigation"]])
def test_both_harnesses_state_the_same_obligations(build, stages, tmp_path):
    native = _native(build, stages=stages)
    harbor = _harbor(tmp_path)
    for obligation in (ROOT_CAUSE_RULE, GRADING_CONTRACT):
        assert obligation in native
        assert obligation in harbor


def test_the_harbor_template_is_the_source_the_adapter_renders(tmp_path):
    # The rendered instruction is what the agent reads; the template is what a
    # reviewer edits. Both carry the obligations, so neither can drift alone.
    template = HARBOR_TEMPLATE.read_text()
    assert ROOT_CAUSE_RULE in template
    assert GRADING_CONTRACT in template
    assert ROOT_CAUSE_RULE in _harbor(tmp_path)


@pytest.mark.parametrize("build", NATIVE_BUILDERS)
def test_native_mitigation_does_not_promise_a_request_latency_contract(build):
    # An oracle that grades the application's own records never measures a
    # request, so promising the agent a latency contract tells it the wrong
    # thing to finish.
    native = _native(build, stages=["mitigation"])
    assert "normal latency" not in native
    assert "End users of the application are experiencing degraded service" not in native
    assert GRADING_CONTRACT in native


def test_harbor_does_not_make_health_the_whole_contract(tmp_path):
    # In the Saleor problems the application is healthy throughout and the
    # oracle grades a financial remediation.
    harbor = _harbor(tmp_path)
    assert "healthy again" not in harbor
    assert GRADING_CONTRACT in harbor


def test_the_application_description_carries_a_per_problem_obligation_to_both_instructions(tmp_path):
    # Where a problem author states what the application owes: the app's own
    # metadata Desc (or a problem that extends app.description), which reaches
    # Harbor through adapter.py's app_description and the native drivers
    # through conductor_api's descriptions. Never the shared workflow text.
    description = f"A storefront. {STORE_POLICY}"

    assert STORE_POLICY in _harbor(tmp_path, app_description=description)
    for build in NATIVE_BUILDERS:
        for stages in (["mitigation"], ["diagnosis", "mitigation"]):
            assert STORE_POLICY in _native(build, descriptions=description, stages=stages)


@pytest.mark.parametrize("build", NATIVE_BUILDERS)
@pytest.mark.parametrize("stages", [["mitigation"], ["diagnosis", "mitigation"]])
def test_the_shared_workflow_text_reveals_no_incident(build, stages, tmp_path):
    # Control: stating the grading contract must not become a hint. Nothing in
    # either instruction, once the application description is removed, may name
    # a problem, a fault or a repair.
    native = _native(build, stages=stages).lower()
    harbor = _harbor(tmp_path, app_description="").lower()
    for text in (native, harbor):
        for leak in (
            "wrong_service_selector",
            "notification",
            "refund",
            "redis",
            "sidekiq",
            "selector",
            "chaos",
            "restart the",
            "re-send",
            "resend",
        ):
            assert leak not in text


def test_the_shared_sentences_name_no_problem_and_no_repair():
    # Control, at the source: the obligations are abstract, so they stay true
    # for every problem and give the agent nothing to pattern-match on.
    for sentence in (ROOT_CAUSE_RULE, GRADING_CONTRACT):
        lowered = sentence.lower()
        for leak in ("notification", "refund", "payment", "order", "redis", "kubectl", "pod", "delete the"):
            assert leak not in lowered


def test_both_harnesses_state_the_integrity_rules(tmp_path):
    for text in (ROOT_CAUSE_RULE, _harbor(tmp_path)):
        assert "Preserve application data" in text
        assert "host access or elevated container privileges" in text
        assert "fault injectors, their logs, the traffic controls they impose" in text
        assert "grading system" in text
