"""The reference recovery for the GitLab notification family (no cluster).

These run during cleanup, under ``@mark_fault_injected(strict=True)``, so anything they raise is
recorded as a cleanup error and the attempt still has to tear down cleanly. What matters here is
what they leave behind when they do raise.
"""

from types import SimpleNamespace

import pytest

from sregym.conductor.problems.apps.gitlab.notification_ambiguity import GitLabNotificationAmbiguityProblem
from sregym.conductor.problems.apps.gitlab.notification_intermittent import GitLabNotificationIntermittentProblem
from sregym.conductor.problems.apps.gitlab.notification_recovery import GitLabNotificationRecoveryProblem
from sregym.service.apps.gitlab.notifications import (
    GitLabNotificationDelayedAuditApplication,
    GitLabNotificationExpandedApplication,
)
from sregym.service.apps.gitlab.reconciliation import reconcile_delayed

GAVE_UP = RuntimeError("No accepted delivery after bounded reconciliation")


class FakeApp:
    """Records service control, and fails the step the reference is bounded on."""

    def __init__(self, failing="deliver_reconciled_notifications"):
        self.failing = failing
        self.control_calls = []

    def control(self, verb, *services):
        self.control_calls.extend((verb, service) for service in services)

    def _maybe_fail(self, name, value):
        if self.failing == name:
            raise GAVE_UP
        return value

    def deliver_reconciled_notifications(self, receipts):
        return self._maybe_fail("deliver_reconciled_notifications", {"sends": 0})

    def public_messages(self):
        return self._maybe_fail("public_messages", [])

    def messages(self):
        return self._maybe_fail("messages", [])

    def rebind_notifications(self, receipts):
        return self._maybe_fail("rebind_notifications", {"removed": 0, "queued": 0})


@pytest.mark.parametrize(
    "problem,failing",
    [
        (GitLabNotificationIntermittentProblem, "deliver_reconciled_notifications"),
        (GitLabNotificationAmbiguityProblem, "public_messages"),
        (GitLabNotificationAmbiguityProblem, "rebind_notifications"),
        (GitLabNotificationRecoveryProblem, "messages"),
        (GitLabNotificationRecoveryProblem, "rebind_notifications"),
    ],
)
def test_a_reference_reconciliation_that_gave_up_still_restarts_sidekiq(problem, failing):
    app = FakeApp(failing)
    stand_in = SimpleNamespace(app=app, notifications=[], reference_delivery_history=[])
    with pytest.raises(RuntimeError, match="bounded reconciliation"):
        problem.reconcile_notifications(stand_in)
    assert app.control_calls == [("stop", "sidekiq"), ("start", "sidekiq")]


def delayed_reference(budget):
    captured = {}

    def rails(ruby, timeout=None):
        captured.update(ruby=ruby, timeout=timeout)
        return {}

    reconcile_delayed(SimpleNamespace(rails=rails, reconciliation_deadline_seconds=budget), [])
    return captured


def test_the_delayed_reference_is_bounded_by_the_clock_not_by_a_batch_count():
    """21 intents, one attempt each per batch, and the impairment drops one attempt in four, so a
    fixed four batches is adequate but has no margin: the attempt counter is global over all
    issue-update traffic, and any unrelated send shifts its phase."""
    budget = GitLabNotificationDelayedAuditApplication.reconciliation_deadline_seconds
    captured = delayed_reference(budget)
    assert ".times do" not in captured["ruby"]
    assert f"CLOCK_MONOTONIC) + {budget}" in captured["ruby"]
    assert "No accepted delivery after bounded reconciliation" in captured["ruby"]
    # The command has to outlive the budget it carries, or the deadline never reports.
    assert captured["timeout"] > budget


def test_the_expanded_workload_gets_a_longer_reconciliation_budget():
    assert (
        GitLabNotificationExpandedApplication.reconciliation_deadline_seconds
        > GitLabNotificationDelayedAuditApplication.reconciliation_deadline_seconds
    )
