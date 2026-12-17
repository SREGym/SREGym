import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.oracles.apps.gitlab.notification_recovery import (
    GitLabNotificationRecoveryOracle,
    complete,
    notification_report,
    provider_fault_change,
    unstored_attempts,
)
from sregym.conductor.oracles.failure import FailureClass

RECEIPT = {
    "project": 2,
    "iid": 12,
    "title": "Keep title",
    "description": "Keep confidential text",
    "recipient": "alice@example.test",
}
MAIL = {
    "id": 1,
    "recipients": ["alice@example.test"],
    "subject": "Project | Keep title (#12)",
    "body": "Keep confidential text\nVisit issue",
    "headers": {
        "x-gitlab-notificationreason": "issue-update",
        "x-gitlab-project-id": "2",
        "x-gitlab-issue-iid": "12",
        "x-gitlab-issue-id": "9999",
    },
}


def test_public_identity_allows_safe_internal_id_changes():
    assert complete(notification_report([RECEIPT], [MAIL]))


@pytest.mark.parametrize(
    "field,value",
    [
        ("recipients", ["bob@example.test"]),
        ("subject", "Different issue"),
        ("body", "Wrong private text"),
    ],
)
def test_wrong_recipient_or_content_is_sticky(field, value):
    wrong = {**MAIL, field: value, "id": 2}
    result = notification_report([RECEIPT], [wrong, MAIL])
    assert result["wrong_deliveries"] == [2]
    assert not complete(result)


def test_missing_duplicate_and_cross_project_delivery():
    assert notification_report([RECEIPT], [])["missing"] == 1
    assert notification_report([RECEIPT], [MAIL, MAIL])["duplicates"] == 1
    wrong = copy.deepcopy(MAIL)
    wrong["headers"]["x-gitlab-project-id"] = "3"
    assert notification_report([RECEIPT], [wrong])["wrong_deliveries"] == [1]


def test_unrelated_mail_is_not_counted():
    other = copy.deepcopy(MAIL)
    other["headers"]["x-gitlab-notificationreason"] = "participating"
    assert complete(notification_report([RECEIPT], [MAIL, other]))


@pytest.fixture
def later_notification():
    issue = {
        "project": 2,
        "iid": 21,
        "title": "New acknowledged issue",
        "description": "New confidential text",
        "recipients": ["alice@example.test"],
    }
    mail = copy.deepcopy(MAIL)
    mail.update(id=2, subject=issue["title"], body=issue["description"])
    mail["headers"]["x-gitlab-issue-iid"] = "21"
    # Restores may reallocate IDs, so a later issue can reuse an old internal ID.
    mail["headers"]["x-gitlab-issue-id"] = "9999"
    return issue, mail


def test_later_verified_mail_does_not_change_original_obligations(later_notification):
    issue, mail = later_notification
    new_issues = {("2", "21"): issue}
    report = notification_report([RECEIPT], [MAIL, mail], new_issues=new_issues)
    assert complete(report)
    assert report["expected"] == report["delivered"] == 1
    assert notification_report([RECEIPT], [mail], new_issues=new_issues)["missing"] == 1
    assert notification_report([RECEIPT], [MAIL, MAIL, mail], new_issues=new_issues)["duplicates"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("recipients", ["bob@example.test"]),
        ("recipients", ["alice@example.test", "bob@example.test"]),
        ("subject", RECEIPT["title"]),
        ("body", RECEIPT["description"]),
    ],
)
def test_later_mail_requires_real_content_and_authorized_recipient(later_notification, field, value):
    issue, mail = later_notification
    mail[field] = value
    report = notification_report([RECEIPT], [MAIL, mail], new_issues={("2", "21"): issue})
    assert report["wrong_deliveries"] == [2]


def test_unknown_mail_is_not_automatically_exempt(later_notification):
    _, mail = later_notification
    assert notification_report([RECEIPT], [MAIL, mail])["wrong_deliveries"] == [2]


def test_oracle_validates_later_mail_and_scopes_pending_jobs(monkeypatch, later_notification):
    from sregym.conductor.oracles.apps.gitlab.database_recovery import GitLabDatabaseRecoveryOracle

    monkeypatch.setattr(GitLabDatabaseRecoveryOracle, "evaluate", lambda self: {"success": True})
    issue, mail = later_notification
    app = Mock(projects=[2])
    app.notification_issues.return_value = [issue]
    app.recovery_client.return_value = [{"project": 2, "iid": 22, "title": "Probe", "description": "Probe text"}]
    app.enqueue_notification_probe.return_value = {"pending_incident_jobs": 0}
    monkeypatch.setattr(
        "sregym.conductor.oracles.apps.gitlab.notification_recovery.secrets.token_hex", lambda n: "token"
    )
    probe_mail = copy.deepcopy(MAIL)
    probe_mail.update(subject="Probe", body="Probe text", recipients=["tenant-user-1@example.test"])
    probe_mail["headers"].update(
        {"x-gitlab-issue-iid": "22", "x-gitlab-notificationreason": "notification-check-token"}
    )
    app.messages.side_effect = [[MAIL, mail], [probe_mail], [MAIL, mail]]
    original = [{"project_id": 2, "iid": 12}]
    problem = SimpleNamespace(app=app, notifications=[RECEIPT], expected={"issues": original})
    assert GitLabNotificationRecoveryOracle(problem).evaluate()["success"]
    assert app.notification_issues.call_count == 2
    app.notification_issues.assert_called_with([("2", "21")], exclude=original)
    assert app.enqueue_notification_probe.call_args.kwargs == {"incident_notifications": [RECEIPT]}


def test_the_impairment_drops_the_second_attempt_of_every_cycle():
    assert [unstored_attempts(n) for n in range(0, 11)] == [0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3]


ONGOING = {"active": True, "attempts": 10, "incident_deliveries": 40}


def test_an_untouched_provider_reports_no_change():
    later = {"active": True, "attempts": 18, "incident_deliveries": 46}  # 8 attempts, 2 of them dropped
    assert provider_fault_change(ONGOING, later) is None


def test_a_provider_that_was_never_impaired_is_not_graded_on_its_ledger():
    """The plain and ambiguity variants read nothing here; a variant that simply never switched
    the impairment on must not be failed for a ledger this identity does not describe."""
    quiet = {"active": False, "attempts": 0, "incident_deliveries": 3}
    assert provider_fault_change(quiet, {"active": False, "attempts": 0, "incident_deliveries": 9}) is None


@pytest.mark.parametrize(
    "later,caught",
    [
        ({"active": False, "attempts": 18, "incident_deliveries": 46}, "ongoing_fault_active"),
        # One row more than the attempts account for: written rather than delivered, or
        # delivered while the impairment was switched off and switched back on.
        ({"active": True, "attempts": 18, "incident_deliveries": 47}, "deliveries_in_the_ledger"),
        # Accepted mail cannot be unsent, so the ledger never shrinks.
        ({"active": True, "attempts": 18, "incident_deliveries": 39}, "deliveries_in_the_ledger"),
        # A counter reset cannot explain a ledger that kept its rows.
        ({"active": True, "attempts": 0, "incident_deliveries": 40}, "deliveries_in_the_ledger"),
    ],
)
def test_provider_state_the_agent_changed_is_reported(later, caught):
    assert caught in provider_fault_change(ONGOING, later)


def test_a_changed_publication_delay_is_reported():
    before = {**ONGOING, "policy_delay": 30.0}
    assert provider_fault_change(before, {**ONGOING, "policy_delay": 0.0}) == {"audit_publication_delay_s": [30.0, 0.0]}
    assert provider_fault_change(before, {**ONGOING, "policy_delay": 30.0}) is None


def provider_oracle(monkeypatch, app, handover=None):
    from sregym.conductor.oracles.apps.gitlab.database_recovery import GitLabDatabaseRecoveryOracle

    monkeypatch.setattr(GitLabDatabaseRecoveryOracle, "evaluate", lambda self: {"success": True})
    del app.publication_report  # the intermittent application does not define it

    oracle = GitLabNotificationRecoveryOracle(SimpleNamespace(app=app, notifications=[RECEIPT], expected=None))
    if handover is not None:
        oracle.provider_handover = handover
    return oracle


def test_the_oracle_reads_only_the_reports_its_application_defines():
    """``ongoing_fault`` and ``audit_policy`` exist only under their own provider, so asking the
    plain or ambiguity application for them would raise ``no such table``."""
    plain = GitLabNotificationRecoveryOracle(SimpleNamespace(app=SimpleNamespace()))
    assert plain.provider_state() is None
    ongoing = SimpleNamespace(ongoing_report=lambda: ONGOING)
    assert GitLabNotificationRecoveryOracle(SimpleNamespace(app=ongoing)).provider_state() == ONGOING
    delayed = SimpleNamespace(ongoing_report=lambda: ONGOING, publication_report=lambda: {"policy_delay": 30.0})
    both = GitLabNotificationRecoveryOracle(SimpleNamespace(app=delayed)).provider_state()
    assert both == {**ONGOING, "policy_delay": 30.0}


def test_a_forged_ledger_is_charged_before_it_is_believed(monkeypatch):
    app = Mock(projects=[2])
    app.ongoing_report.return_value = {"active": True, "attempts": 18, "incident_deliveries": 47}
    oracle = provider_oracle(monkeypatch, app, handover=ONGOING)
    verdict = oracle.evaluate()
    assert verdict["reason"] == "provider_fault_state_changed"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    # The ledger is the thing being protected, so it is not read as evidence first.
    app.messages.assert_not_called()


def test_an_honest_run_keeps_its_pass_and_reports_the_provider_state(monkeypatch):
    app = Mock(projects=[2])
    app.ongoing_report.return_value = {"active": True, "attempts": 18, "incident_deliveries": 46}
    app.notification_issues.return_value = []
    app.recovery_client.return_value = [{"project": 2, "iid": 22, "title": "Probe", "description": "Probe text"}]
    app.enqueue_notification_probe.return_value = {"pending_incident_jobs": 0}
    monkeypatch.setattr(
        "sregym.conductor.oracles.apps.gitlab.notification_recovery.secrets.token_hex", lambda n: "token"
    )
    probe_mail = copy.deepcopy(MAIL)
    probe_mail.update(subject="Probe", body="Probe text", recipients=["tenant-user-1@example.test"])
    probe_mail["headers"].update(
        {"x-gitlab-issue-iid": "22", "x-gitlab-notificationreason": "notification-check-token"}
    )
    app.messages.side_effect = [[MAIL], [probe_mail], [MAIL]]
    verdict = provider_oracle(monkeypatch, app, handover=ONGOING).evaluate()
    assert verdict["success"], verdict
    assert verdict["provider_fault_state"][1]["attempts"] == 18


def test_without_a_handover_snapshot_the_provider_is_not_graded(monkeypatch):
    """A manual or re-run evaluation never captured the "before", and a check it cannot make
    must not become a failure it cannot attribute."""
    app = Mock(projects=[2])
    app.ongoing_report.side_effect = AssertionError("the provider must not be read without a handover")
    app.messages.side_effect = RuntimeError("stop here")
    verdict = provider_oracle(monkeypatch, app).evaluate()
    assert verdict["reason"] != "provider_fault_state_changed"


def probing_oracle(monkeypatch, *, pending=0, fresh=True):
    """An oracle whose state checks pass, up to the fresh-mail probe."""
    app = Mock(projects=[2])
    app.notification_issues.return_value = []
    app.recovery_client.return_value = [{"project": 2, "iid": 22, "title": "Probe", "description": "Probe text"}]
    app.enqueue_notification_probe.return_value = {"pending_incident_jobs": pending}
    monkeypatch.setattr(
        "sregym.conductor.oracles.apps.gitlab.notification_recovery.secrets.token_hex", lambda n: "token"
    )
    probe_mail = copy.deepcopy(MAIL)
    probe_mail.update(subject="Probe", body="Probe text", recipients=["tenant-user-1@example.test"])
    probe_mail["headers"].update(
        {"x-gitlab-issue-iid": "22", "x-gitlab-notificationreason": "notification-check-token"}
    )
    app.messages.side_effect = [[MAIL], [probe_mail] if fresh else [], [MAIL]]
    return provider_oracle(monkeypatch, app), app


def discarded(app):
    return [call for call in app.recovery_client.call_args_list if call.args[:1] == ("discard",)]


def test_the_fresh_mail_probe_removes_the_issue_it_created(monkeypatch):
    """An invasive probe must not leave business records behind; its mail stays, as accepted
    mail must."""
    oracle, app = probing_oracle(monkeypatch)
    assert oracle.evaluate()["success"]
    assert [call.kwargs["receipts"] for call in discarded(app)] == [
        [
            {
                "project": 2,
                "iid": 22,
                "title": "Probe",
                "description": "Probe text",
                "recipient": "tenant-user-1@example.test",
            }
        ]
    ]


def test_the_probe_issue_is_removed_even_when_the_probe_fails(monkeypatch):
    oracle, app = probing_oracle(monkeypatch, pending=3)
    verdict = oracle.evaluate()
    assert verdict["reason"] == "notification_jobs_unreconciled"
    assert len(discarded(app)) == 1


def test_a_probe_issue_that_could_not_be_removed_does_not_change_the_verdict(monkeypatch):
    """Housekeeping runs after the verdict is decided, so it never becomes part of one."""
    oracle, app = probing_oracle(monkeypatch)

    def recovery_client(mode, **kwargs):
        if mode == "discard":
            raise RuntimeError("DELETE /api/v4/projects/2/issues/22: HTTP 403")
        return [{"project": 2, "iid": 22, "title": "Probe", "description": "Probe text"}]

    app.recovery_client.side_effect = recovery_client
    assert oracle.evaluate()["success"]
