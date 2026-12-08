"""The cache writer that causes the OOM must not be an exhibit in the namespace.

The Job ran beside the application under a name that stated the fault and the
component it targeted, with a container called ``flooder``. One
``kubectl get jobs`` was the whole diagnosis. It now runs in the hidden
namespace, which also means it has to address the cache by its full name.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import sregym.generators.fault.inject_app as inject_app_module
from sregym.chaos.artifact import SUSPICIOUS
from sregym.generators.fault.inject_app import ApplicationFaultInjector
from sregym.service.agent_visibility_policy import HIDDEN_WORKLOAD_NAMESPACE

NAMESPACE = "test-astronomy-shop"


@pytest.fixture
def injector(monkeypatch):
    injector = ApplicationFaultInjector.__new__(ApplicationFaultInjector)
    injector.namespace = NAMESPACE
    injector.kubectl = Mock()
    batch = Mock()
    monkeypatch.setattr(inject_app_module.client, "BatchV1Api", lambda: batch)
    return SimpleNamespace(injector=injector, batch=batch)


def test_the_cache_writer_runs_outside_the_application_namespace(injector):
    injector.injector.inject_valkey_memory_disruption()

    call = injector.batch.create_namespaced_job.call_args.kwargs
    job = call["body"]
    assert call["namespace"] == HIDDEN_WORKLOAD_NAMESPACE
    assert job["metadata"]["namespace"] == HIDDEN_WORKLOAD_NAMESPACE
    assert job["metadata"]["namespace"] != NAMESPACE
    injector.injector.kubectl.create_namespace_if_not_exist.assert_called_once_with(HIDDEN_WORKLOAD_NAMESPACE)


def test_neither_the_job_nor_its_container_states_the_fault(injector):
    injector.injector.inject_valkey_memory_disruption()

    job = injector.batch.create_namespaced_job.call_args.kwargs["body"]
    names = [job["metadata"]["name"], *(c["name"] for c in job["spec"]["template"]["spec"]["containers"])]
    assert not [name for name in names if SUSPICIOUS.search(name)]
    assert not [name for name in names if "flood" in name]


def test_the_writer_addresses_the_cache_across_namespaces(injector):
    import base64

    injector.injector.inject_valkey_memory_disruption()

    command = injector.batch.create_namespaced_job.call_args.kwargs["body"]["spec"]["template"]["spec"]["containers"][
        0
    ]["command"][-1]
    encoded = command.split("'")[1]
    script = base64.b64decode(encoded).decode()
    assert f"valkey-cart.{NAMESPACE}.svc.cluster.local" in script
    # The script's own f-strings must survive being carried in as source.
    compile(script, "<flood>", "exec")


def test_recovery_deletes_the_job_where_injection_created_it(injector):
    injector.injector.recover_valkey_memory_disruption()

    call = injector.batch.delete_namespaced_job.call_args.kwargs
    assert call["namespace"] == HIDDEN_WORKLOAD_NAMESPACE
    assert call["name"] == inject_app_module.VALKEY_MEMORY_WRITER_JOB
