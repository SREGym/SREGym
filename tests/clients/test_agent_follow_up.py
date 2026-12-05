"""An agent that ends its turn with the conductor still waiting is re-prompted, inside its budget.

A native session ended `terminal_reason: completed` / `stop_reason: end_turn`
while the agent waited on a background task it had launched. The driver exited,
`main.py` recorded `agent_exited_before_all_stages_completed`, and an agent that
was working scored nothing. These tests pin the re-prompt, the budget that
bounds it, the refusal to start a fresh session, and the control that the
follow-up says nothing about the incident.
"""

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from clients.claudecode import claudecode_agent as base_agent
from clients.claudecode.claudecode_agent import ClaudeCodeAgent
from clients.codex.codex_agent import CodexAgent
from clients.harness import followup
from clients.harness.followup import MAX_FOLLOW_UPS, MIN_REMAINING_S, follow_up_loop, follow_up_prompt
from sregym.agent_launcher import AgentLauncher, AgentProcess

API = "http://conductor.test:8000"


class FakeStatus:
    """The conductor's /status answers, one per call, repeating the last."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def __call__(self, api_base, **_kwargs):
        assert api_base == API
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        return answer


class FakeAgent:
    """An agent whose turns always end without submitting."""

    def __init__(self, code=0):
        self.prompts = []
        self.code = code

    def resume(self, prompt):
        self.prompts.append(prompt)
        return self.code


# --------------------------------------------------------------- the re-prompt


def test_an_open_stage_with_budget_left_is_re_prompted():
    agent = FakeAgent(code=3)
    status = FakeStatus(("mitigation", 900.0), ("done", 400.0))

    code = follow_up_loop(agent.resume, API, return_code=0, status=status)

    assert len(agent.prompts) == 1
    assert "mitigation" in agent.prompts[0]
    assert code == 3


def test_a_diagnosis_stage_still_open_is_re_prompted():
    agent = FakeAgent()
    follow_up_loop(agent.resume, API, return_code=0, status=FakeStatus(("diagnosis", 900.0), ("mitigation", 10.0)))
    assert len(agent.prompts) == 1


@pytest.mark.parametrize("stage", ["done", "tearing_down", "setup", None])
def test_a_closed_stage_is_left_alone(stage):
    agent = FakeAgent()
    code = follow_up_loop(agent.resume, API, return_code=7, status=FakeStatus((stage, 900.0)))
    assert agent.prompts == []
    assert code == 7


def test_an_unreachable_conductor_does_not_re_prompt(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(followup.requests, "get", refuse)
    agent = FakeAgent()
    assert follow_up_loop(agent.resume, API, return_code=1) == 1
    assert agent.prompts == []


# --------------------------------------------------------------- the budget binds


def test_an_exhausted_budget_ends_the_attempt():
    agent = FakeAgent()
    code = follow_up_loop(agent.resume, API, return_code=0, status=FakeStatus(("mitigation", MIN_REMAINING_S)))
    assert agent.prompts == []
    assert code == 0


def test_follow_ups_stop_when_the_budget_runs_down():
    agent = FakeAgent()
    status = FakeStatus(("mitigation", 900.0), ("mitigation", 300.0), ("mitigation", 5.0))
    follow_up_loop(agent.resume, API, return_code=0, status=status)
    assert len(agent.prompts) == 2


def test_a_session_that_keeps_ending_its_turn_is_capped():
    agent = FakeAgent()
    follow_up_loop(agent.resume, API, return_code=0, status=FakeStatus(("mitigation", 9000.0)))
    assert len(agent.prompts) == MAX_FOLLOW_UPS


def test_an_unresumable_session_is_never_restarted():
    # A fresh session would be a second attempt at the problem, outside the
    # budget that is supposed to bound what the agent can try.
    calls = []

    def cannot_resume(prompt):
        calls.append(prompt)
        return None

    code = follow_up_loop(cannot_resume, API, return_code=2, status=FakeStatus(("mitigation", 9000.0)))
    assert len(calls) == 1
    assert code == 2


# --------------------------------------------------------------- the conductor's answer


def _answers(monkeypatch, *payloads):
    answers = iter(payloads)
    monkeypatch.setattr(
        followup.requests,
        "get",
        lambda url, timeout: SimpleNamespace(raise_for_status=lambda: None, json=lambda: next(answers)),
    )


def test_the_status_call_reads_the_stage_and_the_remaining_budget(monkeypatch):
    _answers(monkeypatch, {"stage": "mitigation", "awaiting_submission": True, "agent_remaining_seconds": 42.5})
    assert followup.submission_status(API) == ("mitigation", 42.5)


def test_a_graded_submission_is_not_an_open_stage(monkeypatch):
    # The conductor keeps the stage's name while it grades what the agent sent.
    # Re-prompting then would let the agent edit the cluster under its oracle.
    _answers(monkeypatch, {"stage": "mitigation", "awaiting_submission": False, "agent_remaining_seconds": 900.0})
    assert followup.submission_status(API) == (None, 900.0)
    agent = FakeAgent()
    assert follow_up_loop(agent.resume, API, return_code=0) == 0
    assert agent.prompts == []


def test_a_conductor_that_reports_no_budget_leaves_the_bound_to_the_harness(monkeypatch):
    _answers(monkeypatch, {"stage": "mitigation", "awaiting_submission": True})
    assert followup.submission_status(API) == ("mitigation", None)
    agent = FakeAgent()
    follow_up_loop(agent.resume, API, return_code=0, status=FakeStatus(("mitigation", None), ("done", None)))
    assert len(agent.prompts) == 1


# --------------------------------------------------------------- control


@pytest.mark.parametrize("stage", ["diagnosis", "mitigation"])
def test_the_follow_up_reveals_nothing_about_the_incident(stage):
    prompt = follow_up_prompt(stage, 600.0).lower()
    for leak in ("notification", "refund", "redis", "sidekiq", "pod", "kubectl", "root cause", "restart", "delete"):
        assert leak not in prompt
    # It is a procedural nudge: finish what you started, do not begin again.
    assert "do not start over" in prompt
    assert "600" in prompt


# --------------------------------------------------------------- the agents resume their own session


def _fake_cli(monkeypatch, lines, returncode=0):
    """Stand in for the Claude CLI: emit these lines on stdout, then exit."""

    class Process:
        def __init__(self):
            self.stdout = io.StringIO("\n".join(lines) + "\n")
            self.returncode = returncode

        def wait(self):
            return self.returncode

    monkeypatch.setattr(base_agent.subprocess, "Popen", lambda command, **kwargs: Process())


def test_the_claude_agent_resumes_the_session_the_cli_reported(tmp_path, monkeypatch):
    agent = ClaudeCodeAgent(logs_dir=tmp_path, model_name="claude-test")
    assert agent.resume("follow up") is None, "no session yet, so nothing to resume"

    _fake_cli(monkeypatch, ["npm warn: noise", json.dumps({"type": "system", "session_id": "abc-123"})])
    assert agent.stream(["claude"], {}) == 0
    assert agent.session_id == "abc-123"

    command = agent.cli_command("follow up", resume=True)
    assert command[command.index("--resume") + 1] == "abc-123"
    assert command[command.index("-p") + 1] == "follow up"
    assert "--resume" not in agent.cli_command("first", resume=False)

    # A resumed session can continue under a new id; the newest turn is the
    # one a further follow-up must continue.
    _fake_cli(monkeypatch, [json.dumps({"type": "system", "session_id": "copy-456"})])
    agent.stream(["claude"], {}, append=True)
    assert agent.session_id == "copy-456"


def test_the_claude_agent_ignores_output_that_is_not_a_record(tmp_path, monkeypatch):
    agent = ClaudeCodeAgent(logs_dir=tmp_path, model_name="claude-test")
    _fake_cli(monkeypatch, ["npm warn: something", "{not json", json.dumps({"type": "system"})])
    agent.stream(["claude"], {})
    assert agent.session_id is None


def test_the_codex_agent_resumes_the_thread_the_cli_reported(tmp_path):
    agent = CodexAgent(logs_dir=tmp_path, model_name="gpt-test")
    assert agent.resume("follow up") is None, "no thread yet, so nothing to resume"

    agent.output_path.write_text(json.dumps({"type": "thread.started", "thread_id": "thread-9"}) + "\n")
    assert agent.thread_id == "thread-9"

    with agent.output_path.open("a") as out:
        out.write(json.dumps({"type": "thread.started", "thread_id": "thread-10"}) + "\n")
    assert agent.thread_id == "thread-10", "a follow-up continues the newest turn"

    command = agent._build_command("follow up", resume_thread="thread-10")
    assert command[:4] == ["codex", "exec", "resume", "thread-10"]
    assert command[-2:] == ["--", "follow up"]
    assert "resume" not in agent._build_command("first")


# --------------------------------------------------------------- the drivers wire it up


@pytest.mark.parametrize(
    ("module", "agent_class"),
    [("clients.claudecode.driver", "ClaudeCodeAgent"), ("clients.codex.driver", "CodexAgent")],
)
def test_the_driver_re_prompts_before_it_exits(module, agent_class, monkeypatch, tmp_path):
    driver = importlib.import_module(module)
    runs, resumes = [], []

    class Agent:
        def __init__(self, **_kwargs):
            pass

        @staticmethod
        def ensure_installed(**_kwargs):
            return None

        def run(self, instruction, **_kwargs):
            runs.append(instruction)
            return 0

        def resume(self, prompt):
            resumes.append(prompt)
            return 0

        def get_usage_metrics(self):
            return {}

    _answers(
        monkeypatch,
        {"stage": "mitigation", "awaiting_submission": True, "agent_remaining_seconds": 900.0},
        {"stage": "done", "awaiting_submission": False, "agent_remaining_seconds": 600.0},
    )
    monkeypatch.setattr(driver, agent_class, Agent)
    monkeypatch.setattr(driver, "wait_for_ready_stage", lambda timeout=300: "mitigation")
    monkeypatch.setattr(driver, "get_app_info", lambda: {"app_name": "App", "namespace": "ns", "descriptions": ""})
    monkeypatch.setattr(driver, "resolve_problem_id", lambda cli_problem_id=None: "problem")
    monkeypatch.setattr(driver, "save_results", lambda *args, **kwargs: None)
    monkeypatch.setattr(driver, "get_api_base_url", lambda: API)
    monkeypatch.setattr(sys, "argv", [module, "--logs-dir", str(tmp_path)])

    with pytest.raises(SystemExit) as exit_code:
        driver.main()

    assert exit_code.value.code == 0
    assert len(runs) == 1, "the task instruction is sent once"
    assert len(resumes) == 1, "and the open stage is followed up on the same session"


# --------------------------------------------------------------- what the re-prompt is worth


def _load_main():
    path = Path(__file__).resolve().parents[2] / "main.py"
    spec = importlib.util.spec_from_file_location("sregym_main_for_follow_up_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("submitted", [False, True])
def test_a_run_is_recorded_incomplete_only_when_a_stage_was_left_open(tmp_path, monkeypatch, submitted):
    # Why the follow-up matters: this is the branch that turned a working agent
    # into a zero. An agent that submits during a follow-up never reaches it.
    main = _load_main()
    launcher = AgentLauncher()
    conductor = Mock()
    conductor.problem = None
    conductor.phases = None
    conductor.problems.get_problem_ids.return_value = ["test_fault"]
    conductor.get_agent_kubeconfig_path.return_value = None
    conductor.stage_sequence = [{"name": "mitigation"}]
    conductor.close_submissions.return_value = False
    conductor.missing_submission_stages.return_value = [] if submitted else ["mitigation"]
    conductor.wait_for_submission_work = AsyncMock()

    async def start_problem():
        conductor.results = {}
        conductor.submission_stage = "mitigation"
        return object()

    async def start_agent(_registration):
        process = AgentProcess("codex", Mock(returncode=0))
        launcher._procs[process.name] = process
        return process

    conductor.start_problem = start_problem
    conductor.record_incomplete_attempt.side_effect = lambda reason, **fields: conductor.results.update(
        run_status="incomplete", incomplete_reason=reason, **fields
    )
    conductor.finalize_attempt_status.side_effect = lambda: conductor.results.setdefault("run_status", "complete")
    monkeypatch.setattr(launcher, "ensure_started", start_agent)
    monkeypatch.setattr(main, "LAUNCHER", launcher)
    monkeypatch.setattr(main.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(main.trace_postprocess, "write_trajectory", Mock(return_value=None))
    monkeypatch.chdir(tmp_path)

    rows = main.driver_loop(conductor, ["test_fault"], "codex", n_attempts=1, agent_timeout=60)[0]["codex"]

    assert len(rows) == 1
    if submitted:
        assert rows[0]["run_status"] == "complete"
        assert "incomplete_reason" not in rows[0]
    else:
        assert rows[0]["run_status"] == "incomplete"
        assert rows[0]["incomplete_reason"] == "agent_exited_before_all_stages_completed"
