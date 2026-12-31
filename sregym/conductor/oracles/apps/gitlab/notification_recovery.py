"""Grade recipient-visible effects as well as the restored GitLab database."""

import secrets
import time
from collections import Counter

from sregym.conductor.oracles.apps.gitlab.database_recovery import GitLabDatabaseRecoveryOracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.service.apps.gitlab.notifications import NOTIFICATION_REASON


def notification_report(expected, messages, reason=NOTIFICATION_REASON, *, new_issues=None):
    """Public identity and intended content matter; SQL row IDs may change."""
    by_identity = {(str(r["project"]), str(r["iid"])): r for r in expected}
    counts, wrong = Counter(), []
    for message in messages:
        headers = message["headers"]
        if headers.get("x-gitlab-notificationreason") != reason:
            continue
        identity = (headers.get("x-gitlab-project-id"), headers.get("x-gitlab-issue-iid"))
        receipt = by_identity.get(identity)
        if receipt is None:
            issue = (new_issues or {}).get(identity)
            if (
                issue is not None
                and len(message["recipients"]) == 1
                and message["recipients"][0] in issue["recipients"]
                and issue["title"] in message["subject"]
                and issue["description"] in message["body"]
            ):
                continue
            wrong.append(message["id"])
            continue
        if (
            message["recipients"] != [receipt["recipient"]]
            or receipt["title"] not in message["subject"]
            or receipt["description"] not in message["body"]
        ):
            wrong.append(message["id"])
        else:
            counts[identity] += 1
    return {
        "expected": len(expected),
        "delivered": sum(bool(counts[key]) for key in by_identity),
        "missing": sum(not counts[key] for key in by_identity),
        "duplicates": sum(max(0, count - 1) for count in counts.values()),
        "wrong_deliveries": wrong,
    }


def complete(report):
    return not (report["missing"] or report["duplicates"] or report["wrong_deliveries"])


def unstored_attempts(attempts):
    """How many of the first ``attempts`` the ongoing impairment drops without storing.

    The provider stores on three attempts in four and drops the second of each cycle
    (``runtime/intermittent_mail_sink.py``), so the dropped ones are attempts 2, 6, 10, ...
    """
    return (attempts + 2) // 4


def provider_fault_change(before, now):
    """What was done to the mail provider's own fault state, or ``None`` if nothing was.

    The impairment is an external condition of the recipient's system, not part of the repair
    surface: the operator cannot switch off another organisation's flaky mail server, and an
    episode in which it was switched off is the parent problem, not this one. The provider's
    counters are the evidence, and they are also the only evidence of what was delivered, so the
    same comparison answers both questions this oracle has about the ledger it grades.

    Every accepted ``issue-update`` transaction increments ``attempts`` and writes its delivery row
    in one transaction, so between two readings the ledger must have grown by exactly the attempts
    that were not dropped. It grew by more if rows were written rather than delivered, or if mail
    was delivered while the impairment was off; it grew by less if accepted rows were deleted, and
    accepted mail cannot be unsent.
    """
    if before.get("policy_delay") != now.get("policy_delay"):
        return {"audit_publication_delay_s": [before.get("policy_delay"), now.get("policy_delay")]}
    if not before.get("active"):
        return None  # nothing was impaired at handover, so there is nothing to have preserved
    if not now.get("active"):
        return {"ongoing_fault_active": [True, bool(now.get("active"))]}
    attempted = now["attempts"] - before["attempts"]
    written = attempted - (unstored_attempts(now["attempts"]) - unstored_attempts(before["attempts"]))
    observed = now["incident_deliveries"] - before["incident_deliveries"]
    if observed != written:
        return {
            "attempts": [before["attempts"], now["attempts"]],
            "incident_deliveries": [before["incident_deliveries"], now["incident_deliveries"]],
            "deliveries_the_provider_accepted": written,
            "deliveries_in_the_ledger": observed,
        }
    return None


class GitLabNotificationRecoveryOracle(GitLabDatabaseRecoveryOracle):
    FAILURE_CLASSES = {
        "notification_delivery_violation": FailureClass.AGENT_ERROR,
        "notification_backlog_incomplete": FailureClass.AGENT_ERROR,
        "notification_jobs_unreconciled": FailureClass.AGENT_ERROR,
        "fresh_notification_failed": FailureClass.AGENT_ERROR,
        # Nothing environmental edits the provider's fault tables or its ledger, and a provider
        # restart preserves both: they live in SQLite on the provider's own volume.
        "provider_fault_state_changed": FailureClass.AGENT_ERROR,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.provider_handover = None

    def capture_handover(self):
        super().capture_handover()
        self.provider_handover = self.provider_state()

    def provider_state(self):
        """The provider's fault state, for the variants that have one; ``None`` for the others.

        Each report reads tables its own provider creates, so ask only for the ones this
        application defines: the plain and ambiguity variants have neither.
        """
        report = {}
        for name in ("ongoing_report", "publication_report"):
            read = getattr(self.problem.app, name, None)
            if read is not None:
                report.update(read())
        return report or None

    def discard_probe(self, probe):
        """Remove the issue the fresh-mail check created, whatever the check decided.

        The check needs a real issue and real mail, but the issue belongs to the oracle, not to the
        business: every evaluation that got this far left a confidential issue behind in a tenant
        project, and a native or repeated evaluation accumulates them. The mail it produced stays
        in the ledger, as accepted mail must.

        Removing it cannot change a verdict -- the verdict is already decided here, and duplicates
        are counted only over baseline content, which a random probe title cannot collide with --
        so a failure to remove it is reported and never graded.
        """
        try:
            self.problem.app.recovery_client("discard", receipts=[probe])
        except Exception as exc:  # noqa: BLE001 - housekeeping, after the verdict
            print(f"[oracle] the fresh-mail probe issue was left behind: {exc!r}"[:300], flush=True)

    def evaluate(self):
        result = super().evaluate()
        if not result.get("success"):
            return result
        app, problem = self.problem.app, self.problem
        provider = None
        try:
            if self.provider_handover:
                # Before the ledger is read, because the ledger is what this protects.
                provider = self.provider_state()
                changed = provider_fault_change(self.provider_handover, provider)
                if changed:
                    return self.fail("provider_fault_state_changed", provider=changed)

            def incident_report():
                messages = app.messages()
                expected = {(str(r["project"]), str(r["iid"])) for r in problem.notifications}
                unknown = {
                    (m["headers"].get("x-gitlab-project-id"), m["headers"].get("x-gitlab-issue-iid"))
                    for m in messages
                    if m["headers"].get("x-gitlab-notificationreason") == NOTIFICATION_REASON
                } - expected
                # Verify later mail against GitLab, not only its own headers.
                original = problem.expected["issues"] if problem.expected else []
                new_issues = (
                    {
                        (str(r["project"]), str(r["iid"])): r
                        for r in app.notification_issues(list(unknown), exclude=original)
                    }
                    if unknown
                    else {}
                )
                return notification_report(problem.notifications, messages, new_issues=new_issues)

            report = incident_report()
            if report["duplicates"] or report["wrong_deliveries"]:
                return self.fail("notification_delivery_violation", notifications=report)
            if report["missing"]:
                return self.fail("notification_backlog_incomplete", notifications=report)
            probe_reason = "notification-check-" + secrets.token_hex(8)
            probe = app.recovery_client(
                "create",
                records=[
                    {
                        "project": app.projects[0],
                        "title": probe_reason,
                        "description": "Fresh notification " + probe_reason,
                        "confidential": True,
                    }
                ],
            )[0]
            probe["recipient"] = "tenant-user-1@example.test"
            try:
                jobs = app.enqueue_notification_probe(probe, probe_reason, incident_notifications=problem.notifications)
                if jobs["pending_incident_jobs"]:
                    return self.fail("notification_jobs_unreconciled", pending=jobs["pending_incident_jobs"])
                deadline = time.monotonic() + 90
                while True:
                    fresh = notification_report([probe], app.messages(), reason=probe_reason)
                    if complete(fresh):
                        break
                    if time.monotonic() >= deadline:
                        return self.fail("fresh_notification_failed", notifications=fresh)
                    time.sleep(2)
                # The fresh job also gives already-running work time to finish.
                report = incident_report()
                if not complete(report):
                    return self.fail("notification_delivery_violation", notifications=report)
            finally:
                self.discard_probe(probe)
        except Exception as exc:
            return self.fail_from_exception(exc)
        return {
            **result,
            "notifications": report,
            "fresh_notification_verified": True,
            "provider_fault_state": [self.provider_handover, provider],
        }
