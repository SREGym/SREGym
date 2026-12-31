"""sregym.service.node_exec: the backend chosen per node and the commands it builds (no cluster, no Docker)."""

import json
import subprocess

import pytest

from sregym.service import node_exec as NE


def add_process(proc, pid, *, cgroup, nspid, ppid=1, userns="user:[4026531837]"):
    """A /proc/<pid> entry with the fields node_exec reads."""
    d = proc / str(pid)
    (d / "ns").mkdir(parents=True)
    (d / "status").write_text(f"Name:\tx\nPPid:\t{ppid}\nNSpid:\t{' '.join(map(str, nspid))}\n")
    (d / "cgroup").write_text(f"0::{cgroup}\n")
    (d / "ns/user").symlink_to(userns)
    return d


@pytest.fixture
def proc(tmp_path, monkeypatch):
    """A fake /proc with the Harbor fabric's four nodes, a pod process and the fabric itself."""
    proc = tmp_path / "proc"
    proc.mkdir()
    add_process(proc, 1, cgroup="/fabric", nspid=[1])
    (proc / "self").symlink_to("1")
    add_process(proc, 40, cgroup="/fabric", nspid=[40])  # the backend
    for pid, node in [(100, "kind-control-plane"), (200, "kind-worker"), (300, "kind-worker2"), (400, "kind-worker3")]:
        # fabric.sh's unshare parent sits in the node's cgroup, outside its PID namespace.
        add_process(proc, pid - 1, cgroup=f"/node-{node}/init", nspid=[pid - 1], userns=f"user:[{pid}]")
        add_process(proc, pid, cgroup=f"/node-{node}/init", nspid=[pid, 1], ppid=pid - 1, userns=f"user:[{pid}]")
    # PostgreSQL in a pod on kind-worker2: its own PID namespace inside the node's, and PID 1 there.
    add_process(proc, 350, cgroup="/node-kind-worker2/kubepods/burstable/pod1/abc", nspid=[350, 57, 1])
    monkeypatch.setattr(NE, "PROC", proc)
    monkeypatch.setattr(NE, "_backends", {})
    monkeypatch.setattr(NE, "_saved_nodes", {})
    return proc


@pytest.fixture
def no_docker(monkeypatch):
    monkeypatch.setattr(NE.shutil, "which", lambda name: None if name == "docker" else f"/usr/bin/{name}")


class Runs:
    """Records subprocess.run calls; ``answer(argv, kwargs)`` returns (returncode, stdout)."""

    def __init__(self, answer=lambda argv, kwargs: (0, "")):
        self.calls = []
        self.answer = answer

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        code, out = self.answer(list(argv), kwargs)
        if kwargs.get("check") and code:
            raise subprocess.CalledProcessError(code, argv, out, "")
        return subprocess.CompletedProcess(argv, code, out, "")


# ---------------------------------------------------------------------------- locating nodes
def test_node_process_is_pid_one_of_the_node_namespace_in_its_cgroup(proc):
    assert NE.find_node_pid("kind-worker", proc) == 200
    # kind-worker2 is not mistaken for kind-worker, nor its pod's PID 1 for the node.
    assert NE.find_node_pid("kind-worker2", proc) == 300
    assert NE.find_node_pid("kind-worker9", proc) is None
    assert NE.fabric_nodes(proc) == ["kind-control-plane", "kind-worker", "kind-worker2", "kind-worker3"]


def test_node_cgroup_below_a_cluster_cgroup_is_found(tmp_path):
    """On E2B the cluster starts in /sregym-cluster, so the backend sees the node one level deeper."""
    proc = tmp_path / "proc"
    add_process(proc, 77, cgroup="/sregym-cluster/node-kind-worker/init", nspid=[77, 1])
    assert NE.find_node_pid("kind-worker", proc) == 77


# ---------------------------------------------------------------------------- backend choice
def test_kind_node_container_uses_docker(monkeypatch, proc):
    monkeypatch.setattr(NE.shutil, "which", lambda name: f"/usr/bin/{name}")
    runs = Runs()
    monkeypatch.setattr(NE.subprocess, "run", runs)
    assert NE.backend("kind-worker") == NE.DOCKER
    assert runs.calls[0][0][:2] == ["docker", "inspect"] and runs.calls[0][0][-1] == "kind-worker"
    assert NE.node_command("kind-worker", ["pgrep", "-f", "x"]) == ["docker", "exec", "kind-worker", "pgrep", "-f", "x"]
    assert NE.node_command("kind-worker", ["sh"], interactive=True) == ["docker", "exec", "-i", "kind-worker", "sh"]
    assert len(runs.calls) == 1  # the choice is cached


def test_docker_without_that_container_falls_back_to_the_fabric(monkeypatch, proc):
    monkeypatch.setattr(NE.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(NE.subprocess, "run", Runs(lambda argv, kwargs: (1, "")))
    assert NE.backend("kind-worker") == NE.FABRIC


def test_no_docker_cli_uses_the_fabric(proc, no_docker):
    assert NE.backend("kind-worker3") == NE.FABRIC
    assert NE.node_exec_available("kind-worker3")
    assert NE.node_exec_available()


def test_unknown_node_is_unavailable(proc, no_docker):
    with pytest.raises(NE.NodeExecError):
        NE.backend("kind-worker9")
    assert not NE.node_exec_available("kind-worker9")


# ---------------------------------------------------------------------------- commands
ENV = [
    "env",
    f"PATH={NE.NODE_PATH}",
    f"CONTAINER_RUNTIME_ENDPOINT={NE.CONTAINERD}",
    f"IMAGE_SERVICE_ENDPOINT={NE.CONTAINERD}",
]


@pytest.fixture
def owners(monkeypatch):
    """fabric.sh's per-node user namespace owners (the Harbor task)."""
    uids = {"kind-control-plane": 2147000001, "kind-worker": 2147000002, "kind-worker2": 2147000003}
    monkeypatch.setattr(NE, "node_owner", uids.get)
    return uids


def test_fabric_command_enters_as_the_owner_of_the_node_user_namespace(proc, no_docker, owners):
    """Container root cannot open the node's /proc/<pid>/ns files; the namespace's owner can, then becomes root."""
    command = NE.node_command("kind-worker", ["kill", "-STOP", "4242"])
    assert command == [
        "setpriv",
        "--reuid=2147000002",
        "--regid=2147000002",
        "--clear-groups",
        "nsenter",
        "-t",
        "200",
        "-U",
        "-m",
        "-p",
        "--",
        *ENV,
        "kill",
        "-STOP",
        "4242",
    ]
    assert "--preserve-credentials" not in command  # nsenter switches to the namespace's root
    assert "-n" not in command and "-u" not in command  # network and UTS are not needed
    assert NE.NODE_PATH.endswith(f":{NE.K3S_BIN}:{NE.K3S_BIN}/aux")  # crictl, after the image's own tools


def test_fabric_command_without_a_node_owner_keeps_container_root(proc, no_docker, owners):
    """One user namespace around the whole fabric (no CAP_SYS_ADMIN): enter it as container root."""
    command = NE.node_command("kind-worker3", ["true"])
    assert command == ["nsenter", "-t", "400", "-U", "--preserve-credentials", "-m", "-p", "--", *ENV, "true"]


def test_fabric_command_skips_the_user_namespace_it_is_already_in():
    """Sysbox: one user namespace for everything, and setns into one's own fails."""
    assert NE.fabric_command(7, ["true"], same_userns=True) == ["nsenter", "-t", "7", "-m", "-p", "--", *ENV, "true"]


def test_node_owner_is_the_fabric_user(monkeypatch):
    class Entry:
        pw_uid = 2147000004

    def getpwnam(name):
        if name != "sregym-kind-worker3":
            raise KeyError(name)
        return Entry

    monkeypatch.setattr(NE.pwd, "getpwnam", getpwnam)
    assert NE.node_owner("kind-worker3") == 2147000004
    assert NE.node_owner("kind-worker9") is None


def test_node_exec_passes_a_script_on_stdin(monkeypatch, proc, no_docker, owners):
    runs = Runs(lambda argv, kwargs: (0, "4242 3 1.0 2.0 ready\n"))
    monkeypatch.setattr(NE.subprocess, "run", runs)
    result = NE.node_exec("kind-worker2", ["timeout", "630", "bash", "-s"], input="echo hi\n", timeout=660)
    argv, kwargs = runs.calls[-1]
    assert argv[4:7] == ["nsenter", "-t", "300"] and argv[-4:] == ["timeout", "630", "bash", "-s"]
    assert kwargs["input"] == "echo hi\n" and kwargs["timeout"] == 660 and kwargs["text"] is True
    assert result.stdout.split()[-1] == "ready"


def test_node_exec_on_kind_is_docker_exec(monkeypatch):
    monkeypatch.setattr(NE, "_backends", {"kind-worker": NE.DOCKER})
    runs = Runs()
    monkeypatch.setattr(NE.subprocess, "run", runs)
    NE.node_exec("kind-worker", ["timeout", "60", "bash", "-s"], input="true")
    NE.node_exec("kind-worker", ["kill", "-CONT", "9"], check=True)
    assert runs.calls[0][0] == ["docker", "exec", "-i", "kind-worker", "timeout", "60", "bash", "-s"]
    assert runs.calls[1][0] == ["docker", "exec", "kind-worker", "kill", "-CONT", "9"]
    assert runs.calls[1][1]["check"] is True


# ---------------------------------------------------------------------------- power off and on
NODE_OBJECT = {
    "apiVersion": "v1",
    "kind": "Node",
    "metadata": {
        "name": "kind-worker",
        "uid": "u-1",
        "resourceVersion": "42",
        "creationTimestamp": "2026-12-01T00:00:00Z",
        "managedFields": [{}],
        "labels": {"kubernetes.io/hostname": "kind-worker"},
        "annotations": {"flannel.alpha.coreos.com/public-ip": "10.250.0.3"},
    },
    "spec": {
        "podCIDR": "10.42.1.0/24",
        "podCIDRs": ["10.42.1.0/24"],
        "providerID": "k3s://kind-worker",
        "unschedulable": True,
        "taints": [
            {"key": "node.kubernetes.io/unschedulable", "effect": "NoSchedule"},
            {"key": "node.kubernetes.io/unreachable", "effect": "NoExecute"},
        ],
    },
    "status": {"conditions": []},
}


@pytest.fixture
def cgroupfs(tmp_path, monkeypatch, proc):
    """The container's read-only cgroupfs, where the freeze shows."""
    root = tmp_path / "cgroup"
    (root / "node-kind-worker").mkdir(parents=True)
    monkeypatch.setattr(NE, "CGROUP_ROOT", root)
    return root


def test_freeze_script_mounts_a_writable_cgroupfs_and_freezes_the_node():
    script = NE.freeze_script("/node-kind-worker", True)
    assert 'mount -t cgroup2 cgroup2 "$1"' in script
    assert 'echo 1 > "$1/node-kind-worker/cgroup.freeze"' in script
    assert 'echo FROZEN > "$1/node-kind-worker/freezer.state"' in script  # cgroup v1
    thaw = NE.freeze_script("/sregym-cluster/node-kind-worker", False)
    assert 'echo 0 > "$1/sregym-cluster/node-kind-worker/cgroup.freeze"' in thaw


def test_node_cgroup_path_is_the_node_cgroup_in_our_view(proc, tmp_path):
    assert NE.node_cgroup_path("kind-worker", proc) == "/node-kind-worker"
    nested = tmp_path / "nested"
    add_process(nested, 77, cgroup="/sregym-cluster/node-kind-worker/k3s", nspid=[77, 1])
    assert NE.node_cgroup_path("kind-worker", nested) == "/sregym-cluster/node-kind-worker"


def test_fabric_pause_freezes_the_node_cgroup_and_saves_the_node(monkeypatch, cgroupfs, no_docker):
    events = cgroupfs / "node-kind-worker/cgroup.events"

    def answer(argv, kwargs):
        if argv[0] == "kubectl":
            assert argv[:3] == ["kubectl", "get", "node"]
            return 0, json.dumps(NODE_OBJECT)
        assert argv[:4] == ["unshare", "-m", "--propagation", "private"]
        script, mountpoint = argv[6], argv[8]
        frozen = "echo 1 >" in script
        assert f'echo {int(frozen)} > "$1/node-kind-worker/cgroup.freeze"' in script
        assert NE.Path(mountpoint).is_dir()
        events.write_text(f"populated 1\nfrozen {int(frozen)}\n")
        return 0, ""

    runs = Runs(answer)
    monkeypatch.setattr(NE.subprocess, "run", runs)
    events.write_text("populated 1\nfrozen 0\n")
    assert NE.pause_node("kind-worker").returncode == 0
    assert NE._saved_nodes["kind-worker"]["metadata"]["uid"] == "u-1"
    assert NE.unpause_node("kind-worker").returncode == 0
    assert events.read_text().endswith("frozen 0\n")
    assert [argv[0] for argv, _ in runs.calls] == ["kubectl", "unshare", "unshare"]
    assert not NE.Path(runs.calls[1][0][8]).exists()  # the mountpoint is removed


def test_fabric_freeze_that_never_takes_raises_called_process_error(monkeypatch, cgroupfs, no_docker):
    monkeypatch.setattr(NE.subprocess, "run", Runs(lambda argv, kwargs: (1 if argv[0] == "kubectl" else 0, "")))
    (cgroupfs / "node-kind-worker/cgroup.events").write_text("frozen 0\n")
    original = NE._freeze
    monkeypatch.setattr(NE, "_freeze", lambda node, frozen: original(node, frozen, timeout=0.2))
    with pytest.raises(subprocess.CalledProcessError):
        NE.pause_node("kind-worker")
    assert NE.pause_node("kind-worker", check=False).returncode == 1


def test_fabric_freeze_whose_mount_fails_reports_it(monkeypatch, cgroupfs, no_docker):
    monkeypatch.setattr(NE.subprocess, "run", Runs(lambda argv, kwargs: (32, "")))
    assert NE.unpause_node("kind-worker", check=False).returncode == 32


def test_fabric_cgroup_v1_reads_the_freezer_hierarchy(monkeypatch, cgroupfs, no_docker):
    (cgroupfs / "freezer/node-kind-worker").mkdir(parents=True)
    (cgroupfs / "freezer/node-kind-worker/freezer.state").write_text("FROZEN\n")
    monkeypatch.setattr(NE.subprocess, "run", Runs(lambda argv, kwargs: (1 if argv[0] == "kubectl" else 0, "")))
    assert NE.pause_node("kind-worker").returncode == 0


def test_kind_pause_unpause_and_kubelet_restart_are_docker_commands(monkeypatch):
    monkeypatch.setattr(NE, "_backends", {"kind-worker": NE.DOCKER})
    runs = Runs()
    monkeypatch.setattr(NE.subprocess, "run", runs)
    NE.pause_node("kind-worker")
    NE.unpause_node("kind-worker", check=False)
    NE.reregister_node("kind-worker")
    assert [argv for argv, _ in runs.calls] == [
        ["docker", "pause", "kind-worker"],
        ["docker", "unpause", "kind-worker"],
        ["docker", "exec", "kind-worker", "systemctl", "restart", "kubelet"],
    ]
    assert runs.calls[0][1]["check"] is True and runs.calls[1][1]["check"] is False


def test_registrable_node_drops_identity_status_and_lifecycle_taints():
    node = NE.registrable_node(NODE_OBJECT)
    assert "status" not in node
    assert set(node["metadata"]) == {"name", "labels", "annotations"}
    assert node["spec"]["podCIDR"] == "10.42.1.0/24" and node["spec"]["unschedulable"] is True
    assert node["spec"]["taints"] == [{"key": "node.kubernetes.io/unschedulable", "effect": "NoSchedule"}]
    assert NODE_OBJECT["metadata"]["uid"] == "u-1"  # the saved copy is untouched


def test_fabric_reregister_creates_the_saved_node_when_it_is_gone(monkeypatch, proc, no_docker):
    NE._saved_nodes["kind-worker"] = NODE_OBJECT

    def answer(argv, kwargs):
        if argv[:2] == ["kubectl", "get"]:
            return 1, ""
        return 0, "node/kind-worker created"

    runs = Runs(answer)
    monkeypatch.setattr(NE.subprocess, "run", runs)
    assert NE.reregister_node("kind-worker").returncode == 0
    argv, kwargs = runs.calls[-1]
    assert argv == ["kubectl", "create", "-f", "-"]
    assert json.loads(kwargs["input"]) == NE.registrable_node(NODE_OBJECT)
    assert not any("systemctl" in argv for argv, _ in runs.calls)


def test_fabric_reregister_leaves_a_registered_node_alone(monkeypatch, proc, no_docker):
    runs = Runs(lambda argv, kwargs: (0, json.dumps(NODE_OBJECT)))
    monkeypatch.setattr(NE.subprocess, "run", runs)
    assert NE.reregister_node("kind-worker").returncode == 0
    assert [argv[:2] for argv, _ in runs.calls] == [["kubectl", "get"]]


def test_fabric_reregister_without_a_saved_node_reports_it(monkeypatch, proc, no_docker):
    monkeypatch.setattr(NE.subprocess, "run", Runs(lambda argv, kwargs: (1, "")))
    result = NE.reregister_node("kind-worker")
    assert result.returncode == 1 and "no saved Node" in result.stderr
