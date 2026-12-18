"""Lock leaks for Slack Spine."""

from __future__ import annotations

import time

from sregym.conductor.oracles.scenario import CheckResult
from sregym.conductor.problems.apps.slack_spine.base import SlackSpineProblem
from sregym.conductor.problems.apps.slack_spine.components import TERMINATE_HOLDERS_SQL, SlackLeg
from sregym.service.apps.helpers import image_reference


class SessionHandoffLock(SlackLeg):
    """The deployed release's session-scoped sequencer handoff leaks a cohort's row lock.

    The message role persists its checkpoint/handoff mode in ``app_kv_state``.
    In ``session`` mode a retry-reused database lease keeps one seeded channel
    cohort's ``channel_seq`` row locked in an idle transaction. The durable
    repair persists ``request`` mode (``PUT /admin/checkpoint``, write-only)
    and reloads, which restarts the role's process. ``GET /internal/s13/cp``
    reports the persisted mode and the role's process boot counter.
    """

    component = "message/message.sequencer"
    RECURRENCE_WAIT_S = 30

    def __init__(self) -> None:
        super().__init__()
        #: ``starts`` as the agent was handed it. A live request mode has to sit
        #: on a later boot of the role's process than this one.
        self.injected_starts: int | None = None

    def deploy_values(self):
        return {"images": {"app": image_reference("slack-spine-app-v3")}}

    def _mode(self) -> dict:
        return self.slack.admin("message", "/internal/s13/cp")

    @staticmethod
    def _counter(mode: dict, field: str) -> int | None:
        """``mode[field]`` when it is a real integer counter, else ``None``.

        Absent and non-integer values are not evidence of anything, so they
        must not satisfy a check. The previous form read both counters with
        ``or 0`` and compared them, so a reply that dropped either field
        proved the repair live with ``0 >= 0``.
        """
        value = mode.get(field)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def _arm_session_handoff(self) -> None:
        """Put the role back on the session handoff the faulty release ships with.

        ``recover`` is the repair, so on a recovered cluster nothing would put
        the role back into ``session`` mode and a second injection would wait
        out its whole timeout for a lock holder that cannot appear.
        """
        if self._mode().get("mode") == "session":
            return
        self.slack.admin("message", "/admin/checkpoint", "PUT", {"mode": "session"})
        self.slack.admin("message", "/admin/reload", "POST")

    def inject(self) -> None:
        self._arm_session_handoff()
        self.wait_for(lambda: self.holder_count() > 0, timeout_s=600, what="a leaked channel_seq lock holder")
        self.injected_starts = self._counter(self._mode(), "starts")

    def recover(self) -> None:
        self.slack.admin("message", "/admin/checkpoint", "PUT", {"mode": "request"})
        self.slack.admin("message", "/admin/reload", "POST")
        self.slack.psql(TERMINATE_HOLDERS_SQL)

    def _state_checks(self, phase: str, reason: str = "fault_still_present") -> list[CheckResult]:
        mode = self._mode()
        holders = self.holder_count()
        starts = self._counter(mode, "starts")
        # A PUT without a reload persists the mode but leaves the process on the
        # session handoff it booted with, and so does writing app_kv_state
        # directly. ``starts`` is the boot counter the reference repair waits on
        # (solve.sh); requiring it to advance past the value handed to the agent
        # is what separates a live request mode from a merely stored one.
        live = (
            mode.get("mode") == "request"
            and starts is not None
            and self.injected_starts is not None
            and starts > self.injected_starts
        )
        return [
            CheckResult(
                f"request_mode_persisted@{phase}",
                mode.get("mode") == "request" and mode.get("persisted", True) is not False,
                reason=reason,
                detail=mode,
            ),
            CheckResult(
                f"request_mode_live@{phase}",
                live,
                reason=reason,
                detail={**mode, "starts_at_injection": self.injected_starts},
            ),
            CheckResult(
                f"no_channel_seq_lock_holder@{phase}", holders == 0, reason=reason, detail={"holders": holders}
            ),
        ]

    def checks(self, phase: str) -> list[CheckResult]:
        return self._state_checks(phase)

    def challenges(self):
        def restart() -> CheckResult:
            try:
                self.slack.rollout_restart("deployment", "svc-message")
            except Exception as exc:
                return CheckResult(
                    "message_restart_challenge", False, reason="challenge_failed", detail={"error": str(exc)}
                )
            time.sleep(self.RECURRENCE_WAIT_S)
            post = self._state_checks("post_restart", reason="repair_not_durable")
            failed = [r.name for r in post if not r.passed]
            return CheckResult(
                "handoff_repair_survives_restart",
                not failed,
                reason="repair_not_durable",
                detail={"checks": [r.as_dict() for r in post]},
            )

        return [restart]

    def describe(self) -> str:
        return (
            "The deployed slack-app release runs the message sequencer handoff in session mode; a retry-reused "
            "lease leaves one channel cohort's channel_seq row locked in an idle transaction."
        )


class SlackDistractorVolumeSeqLock(SlackSpineProblem):
    """Adapted from Incident Arena task 019: session-scoped sequencer handoff leaks a cohort lock under heavy log noise."""

    TASK = "019--slack-spine--13-P1-distractor-volume-shell-f73987d7"
    PROBLEM_ID = "slack_distractor_volume_seq_lock"
    # The faulty release is deployed from the start.
    HEALTHY_BASELINE = False

    def build_legs(self):
        return [SessionHandoffLock()]
