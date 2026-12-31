"""Pausing the GitLab platform team's activity (no cluster).

The injector pauses the team between its own steps, so the pause has to be cheap and safe to take at
any point of the lifecycle -- including before the activity thread has been started, or after it has
finished, where nothing is left to reach an idle point and announce it.
"""

import threading
import time

import pytest

from sregym.conductor.problems.apps.gitlab.team_notifications_missing import GitLabTeamNotificationsMissing

pause_activity = GitLabTeamNotificationsMissing.pause_activity


class Activity:
    """Just the pause bookkeeping of the problem, without its application or cluster."""

    def __init__(self, thread=None):
        self._pause = threading.Event()
        self._idle = threading.Event()
        self._activity = thread


def test_pausing_activity_that_was_never_started_returns_at_once():
    state = Activity()
    began = time.monotonic()
    pause_activity(state, timeout=30)
    assert time.monotonic() - began < 1  # not the whole timeout, and no exception
    assert state._pause.is_set()


def test_pausing_activity_whose_thread_has_finished_returns_at_once():
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    state = Activity(thread)
    began = time.monotonic()
    pause_activity(state, timeout=30)
    assert time.monotonic() - began < 1


def test_a_running_loop_that_never_reaches_an_idle_point_still_raises():
    """The control: with the workload actually running, an unreachable pause is still an error."""
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="idle point"):
            pause_activity(Activity(thread), timeout=0.2)
    finally:
        stop.set()
        thread.join(timeout=5)


def test_a_running_loop_that_reaches_an_idle_point_is_paused():
    state = Activity()
    stop = threading.Event()

    def loop():  # an activity loop that keeps announcing it is between actions
        while not stop.is_set():
            state._idle.set()
            stop.wait(0.01)

    state._activity = threading.Thread(target=loop, daemon=True)
    state._activity.start()
    try:
        pause_activity(state, timeout=5)
        assert state._pause.is_set()
    finally:
        stop.set()
        state._activity.join(timeout=5)
