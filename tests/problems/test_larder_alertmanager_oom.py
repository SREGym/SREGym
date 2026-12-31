"""Exercise the Larder injector's restart decision without a cluster or a real flood."""

import shutil
import subprocess
from copy import deepcopy
from unittest.mock import Mock

import pytest

from sregym.conductor.problems.apps.larder import partner_outages_unpaged as incident
from sregym.service import node_exec

UID = "97cf234e-ee18-45da-a427-3440b5b3279d"
CID = "a" * 64
PARENT = (
    "/sys/fs/cgroup/kubelet.slice/kubelet-kubepods.slice/kubelet-kubepods-burstable.slice/"
    f"kubelet-kubepods-burstable-pod{UID.replace('-', '_')}.slice"
)
NODE = "larder-check-1229-control-plane"
NOW = 1798521655
BEFORE = "low 0\nmax 11\noom 2\noom_kill 1\noom_group_kill 0\n"
AFTER = "low 0\nmax 100\noom 4\noom_kill 2\noom_group_kill 0\n"


@pytest.fixture
def run(monkeypatch):
    """Script the preceding outages; stop just after the restart gate, before the next outage."""
    problem = object.__new__(incident.LarderPartnerOutagesUnpaged)
    problem.events = []
    problem.app = app = Mock()
    app.before = {
        "metadata": {"uid": UID},
        "spec": {
            "nodeName": NODE,
            "containers": [{"name": "alertmanager", "resources": {"limits": {"memory": "128Mi"}}}],
        },
        "status": {
            "containerStatuses": [{"name": "alertmanager", "containerID": f"containerd://{CID}", "restartCount": 0}]
        },
    }
    app.after = deepcopy(app.before)
    app.last = {
        "containerID": f"containerd://{CID}",
        "exitCode": 137,
        "reason": "Error",
        "finishedAt": incident._iso(NOW),
    }
    app.after["status"]["containerStatuses"][0].update(
        containerID="containerd://" + "b" * 64, restartCount=1, lastState={"terminated": app.last}
    )
    app.am_pod.side_effect = lambda: app.after if problem.flood.called else app.before
    app.am_container.side_effect = lambda: app.am_pod()["status"]["containerStatuses"][0]
    problem.flood = Mock(return_value={"error": "RemoteDisconnected", "bytes": 24910000})
    problem.incident_for = problem.case_for = Mock(return_value={"id": 1})
    problem.am_started = Mock(return_value=NOW - 600)
    monkeypatch.setattr(incident.time, "time", lambda: NOW)
    monkeypatch.setattr(incident.time, "sleep", lambda _: None)

    def wait(what, predicate, *args, **kwargs):
        if what == "payments alert firing again":
            raise StopIteration("restart accepted")
        return {
            "Alertmanager after the roll": NOW - 600,
            "both resolutions delivered": [{"resolved_at": NOW}, {"resolved_at": NOW}, {"closed_at": NOW}],
            "delivery slots page": {"id": 4, "created_at": NOW - 90},
            "delivery slots case": {"id": 3},
        }.get(what, True)

    problem._wait = wait
    app.leaf = f"{PARENT}/cri-containerd-{CID}.scope"
    app.counters = [BEFORE, AFTER]

    def read(node, argv, **kwargs):
        assert node == NODE
        if argv[0] == "find":
            cid = "b" * 64 if problem.flood.called else CID
            assert f"cri-containerd-{cid}.scope" in argv
            return Mock(stdout=app.leaf.replace(CID, cid) + "\n")
        assert argv == ["cat", f"{PARENT}/memory.events"]
        assert problem.flood.called == (len(app.counters) == 1)
        return Mock(stdout=app.counters.pop(0))

    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(node_exec, "backend", Mock(return_value=node_exec.DOCKER))
    monkeypatch.setattr(node_exec, "node_exec", Mock(side_effect=read))
    return problem


@pytest.mark.parametrize("kills", [2, 3])
def test_kind_matches_one_restart_even_if_the_kernel_kills_a_group(run, kills):
    run.app.counters[1] = AFTER.replace("oom_kill 2", f"oom_kill {kills}")
    with pytest.raises(StopIteration, match="restart accepted"):
        run.inject_fault()
    assert run.events[-1]["last_state"]["reason"] == "Error"
    assert run.events[-1]["oom_before"]["oom_kill"] == 1
    assert run.events[-1]["oom_after"]["oom_kill"] == kills


@pytest.mark.parametrize("after", [BEFORE, "oom 2\noom_kill 2", "oom 4\noom_kill 1", "", "oom_kill invalid"])
def test_signal_only_stale_or_ambiguous_counters_do_not_prove_an_oom(run, after):
    run.app.counters[1] = after
    with pytest.raises(RuntimeError, match="OOM"):
        run.inject_fault()
    assert run.events[-1]["oom_before"]["oom_kill"] == 1


@pytest.mark.parametrize(
    "change",
    [
        lambda a: a.after["metadata"].update(uid="other"),
        lambda a: a.after["spec"].update(nodeName="another-node"),
        lambda a: a.after["status"]["containerStatuses"][0].update(restartCount=2),
        lambda a: a.last.update(containerID="containerd://" + "c" * 64),
        lambda a: a.last.update(reason="Completed"),
        lambda a: a.last.update(exitCode=1),
        lambda a: a.last.update(finishedAt=incident._iso(NOW - 1)),
        lambda a: a.before["spec"]["containers"].append({"name": "sidecar"}),
        lambda a: a.before["spec"].update(initContainers=[{"name": "sidecar", "restartPolicy": "Always"}]),
        lambda a: a.before["spec"]["containers"][0]["resources"]["limits"].update(memory="1Gi"),
        lambda a: a.before["spec"].update(nodeName="--help"),
        lambda a: a.before["metadata"].update(uid="../../other"),
        lambda a: a.before["status"]["containerStatuses"][0].update(containerID="containerd://*"),
        lambda a: setattr(a, "leaf", a.leaf.replace("pod97cf", "pod1234")),
        lambda a: setattr(a, "leaf", a.leaf.replace("kubelet.slice/", "../")),
        lambda a: setattr(a, "leaf", a.leaf + "\n" + a.leaf),
    ],
)
def test_mismatched_restart_or_untrusted_location_fails_closed(run, change):
    change(run.app)
    with pytest.raises(RuntimeError, match="OOM"):
        run.inject_fault()


@pytest.mark.parametrize("reason", ["Error", "OOMKilled"])
def test_harbor_uses_only_the_runtime_reason_without_reading_the_node(run, monkeypatch, reason):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    run.app.last["reason"] = reason
    with pytest.raises(StopIteration if reason == "OOMKilled" else RuntimeError):
        run.inject_fault()
    node_exec.backend.assert_not_called()
    node_exec.node_exec.assert_not_called()


def test_unavailable_node_does_not_break_an_explicit_runtime_oom(run):
    node_exec.node_exec.side_effect = subprocess.TimeoutExpired("find", 5)
    run.app.last["reason"] = "OOMKilled"
    with pytest.raises(StopIteration, match="restart accepted"):
        run.inject_fault()


def test_graceful_control_never_needs_oom_evidence(run):
    run.healthy_control = True
    with pytest.raises(StopIteration, match="restart accepted"):
        run.inject_fault()
    run.flood.assert_not_called()
    node_exec.node_exec.assert_not_called()


def test_non_docker_node_is_not_probed(run):
    node_exec.backend.return_value = node_exec.FABRIC
    with pytest.raises(RuntimeError, match="OOM"):
        run.inject_fault()
    node_exec.node_exec.assert_not_called()
