"""The cache writer that causes the OOM must not announce the fault in its name.

The Job is the incident's cause: the diagnosis oracle asks the agent to name
the workload flooding the cache, and the repair is to stop it, so it stays
beside the application where it can be read and deleted. What it was called is
the problem. ``valkey-memory-flood``, with a container named ``flooder``, named
the fault and the component it targeted, so one ``kubectl get jobs`` was the
whole diagnosis.
"""

import base64
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import sregym.generators.fault.inject_app as inject_app_module
from sregym.chaos.artifact import SUSPICIOUS
from sregym.generators.fault.inject_app import ApplicationFaultInjector

NAMESPACE = "test-astronomy-shop"


@pytest.fixture
def injector(monkeypatch):
    injector = ApplicationFaultInjector.__new__(ApplicationFaultInjector)
    injector.namespace = NAMESPACE
    injector.kubectl = Mock()
    batch = Mock()
    monkeypatch.setattr(inject_app_module.client, "BatchV1Api", lambda: batch)
    return SimpleNamespace(injector=injector, batch=batch)


def test_neither_the_job_nor_its_container_states_the_fault(injector):
    injector.injector.inject_valkey_memory_disruption()

    job = injector.batch.create_namespaced_job.call_args.kwargs["body"]
    names = [job["metadata"]["name"], *(c["name"] for c in job["spec"]["template"]["spec"]["containers"])]
    assert not [name for name in names if SUSPICIOUS.search(name)]
    assert not [name for name in names if "flood" in name or "memory" in name]


def test_the_writer_stays_where_the_agent_can_find_and_stop_it(injector):
    injector.injector.inject_valkey_memory_disruption()

    call = injector.batch.create_namespaced_job.call_args.kwargs
    assert call["namespace"] == NAMESPACE
    assert call["body"]["metadata"]["namespace"] == NAMESPACE


def test_the_writer_still_floods_the_cache(injector):
    injector.injector.inject_valkey_memory_disruption()

    command = injector.batch.create_namespaced_job.call_args.kwargs["body"]["spec"]["template"]["spec"]["containers"][
        0
    ]["command"][-1]
    script = base64.b64decode(command.split("'")[1]).decode()
    assert "valkey-cart" in script
    # The script's own f-strings must survive being carried in as source.
    compile(script, "<writer>", "exec")


def test_recovery_deletes_the_job_injection_created(injector):
    injector.injector.recover_valkey_memory_disruption()

    call = injector.batch.delete_namespaced_job.call_args.kwargs
    assert call["namespace"] == NAMESPACE
    assert call["name"] == inject_app_module.VALKEY_MEMORY_WRITER_JOB
