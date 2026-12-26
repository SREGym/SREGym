from types import SimpleNamespace

from sregym.conductor.problems.apps.slack_spine.scheduling import TaintNoTolerationSlack


def test_construction_does_not_list_the_cluster_nodes(offline_port_cluster):
    # The Harbor task generator builds every problem without a cluster, so a
    # constructor that lists nodes makes the problem ungeneratable.
    problem = TaintNoTolerationSlack()

    assert problem.faulty_nodes == []
    assert not problem.kubectl.core_v1_api.list_node.called


def test_injection_taints_the_nodes_it_listed(offline_port_cluster, monkeypatch):
    problem = TaintNoTolerationSlack()
    selector = SimpleNamespace(spec=SimpleNamespace(selector=SimpleNamespace(match_labels={"app": "svc-thread"})))
    monkeypatch.setattr(type(problem.kubectl), "get_deployment", lambda *a, **kw: selector)
    commands = []
    monkeypatch.setattr(type(problem.kubectl), "exec_command_checked", lambda _self, cmd, **kw: commands.append(cmd))

    problem.inject_fault()

    assert problem.faulty_nodes == ["worker"]
    assert "kubectl taint node worker sre-fault=blocked:NoSchedule --overwrite" in commands


def test_recovery_untaints_every_node_without_an_injection_in_this_process(offline_port_cluster, monkeypatch):
    # Recovery can run in a process that never injected (a resumed or
    # standalone recovery), which used to leave every node tainted.
    problem = TaintNoTolerationSlack()
    commands = []
    monkeypatch.setattr(type(problem.kubectl), "exec_command", lambda _self, cmd, **kw: commands.append(cmd))

    problem.recover_fault()

    assert "kubectl taint node worker sre-fault=blocked:NoSchedule-" in commands
