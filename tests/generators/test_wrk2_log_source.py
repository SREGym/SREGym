"""The SLO is read from the generator pod that is actually producing rounds."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from sregym.generators.workload.wrk2 import Wrk2WorkloadManager


def pod(name, phase, minute):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, creation_timestamp=datetime(2026, 1, 1, 0, minute, tzinfo=UTC)),
        status=SimpleNamespace(phase=phase),
    )


def manager(pods):
    wrk = Wrk2WorkloadManager.__new__(Wrk2WorkloadManager)
    wrk.namespace = "app"
    wrk.job_name = "wrk2-job"
    wrk.core_v1_api = SimpleNamespace(
        list_namespaced_pod=lambda namespace, label_selector: SimpleNamespace(items=pods)
    )
    return wrk


def test_a_crashed_generator_does_not_become_the_log_source():
    """restartPolicy: Never leaves the failed pod beside its replacement."""
    failed, replacement = pod("wrk2-job-first", "Failed", 0), pod("wrk2-job-second", "Running", 5)
    assert manager([failed, replacement])._generator_pod() is replacement
    assert manager([replacement, failed])._generator_pod() is replacement


def test_the_newest_running_generator_is_preferred():
    older, newer = pod("wrk2-job-a", "Running", 1), pod("wrk2-job-b", "Running", 9)
    assert manager([newer, older])._generator_pod() is newer


def test_a_finished_run_is_still_readable():
    completed = pod("wrk2-job-done", "Succeeded", 3)
    assert manager([pod("wrk2-job-old", "Failed", 1), completed])._generator_pod() is completed


def test_no_generator_pod_is_reported():
    with pytest.raises(Exception, match="No pods found for job wrk2-job"):
        manager([])._generator_pod()
