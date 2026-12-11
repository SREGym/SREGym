import asyncio
from types import SimpleNamespace

import pytest

from clients.stratus.tools.submit_tool import _require_accepted_submission
from mcp_server import submit_server


@pytest.mark.parametrize(
    ("answer", "stage", "expected_payload"),
    [
        ("root cause", "diagnosis", {"solution": "root cause", "stage": "diagnosis"}),
        ("", "mitigation", {"solution": "", "stage": "mitigation"}),
        ("", None, {"solution": ""}),
    ],
)
def test_submission_mcp_forwards_the_stage(monkeypatch, answer, stage, expected_payload):
    request = {}

    def post(url, *, json, headers, timeout):
        request.update(url=url, json=json, headers=headers, timeout=timeout)
        return SimpleNamespace(status_code=200, text='{"status":"200"}')

    monkeypatch.setattr(submit_server.requests, "post", post)

    # submit is an async handler that offloads the POST to a thread.
    response = asyncio.run(submit_server.submit.fn(answer, stage=stage))

    assert response["status"] == "200"
    assert request["json"] == expected_payload
    assert request["timeout"] == 310


def test_stratus_manual_submission_rejects_an_mcp_error():
    with pytest.raises(RuntimeError, match="rejected the mitigation submission"):
        _require_accepted_submission(
            {"status": "error", "text": "evaluation in progress"},
            "mitigation",
        )


@pytest.mark.parametrize("status", ["200", "done"])
def test_stratus_manual_submission_accepts_success_statuses(status):
    _require_accepted_submission({"status": status}, "mitigation")


def test_the_submit_tool_description_does_not_name_the_benchmark():
    """The tool list is rendered into the agent's prompt on every turn.

    It is the one surface the agent cannot choose not to read, so a word like
    "benchmark" there tells it what kind of system it is in before it has run a
    single command.
    """
    from sregym.chaos.artifact import SUSPICIOUS
    from sregym.conductor import conductor_api

    descriptions = [submit_server.submit.description, conductor_api.submit_via_conductor.description]

    assert all(descriptions), "the submit tools carry no description, so this test proves nothing"
    for description in descriptions:
        assert not SUSPICIOUS.search(description), f"submit tool description discloses the benchmark: {description}"
