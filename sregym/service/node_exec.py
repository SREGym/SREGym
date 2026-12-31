"""Run commands on a Kubernetes node, on KIND or on the Harbor runtime.

On KIND every node is a Docker container, and problems act on it with
``docker exec``, ``docker pause`` and ``systemctl restart kubelet``. The Harbor
runtime (docker/userns-k3s) has no Docker CLI: there is one task container, and
each node (``kind-control-plane``, ``kind-worker``, ...) is a ``k3s server`` or
``k3s agent`` process tree in its own user, mount, network, UTS, IPC, cgroup and
PID namespaces, under the cgroup ``node-<node name>`` (fabric.sh). PID 1 of the
node's PID namespace is ``k3s init``, which runs the ``k3s server``/``k3s agent``
process that embeds the kubelet.

This module picks the backend per node: ``docker`` when the Docker CLI exists
and the node is a container, otherwise ``fabric``, which enters the node's user,
mount and PID namespaces with ``nsenter`` (as docker/userns-k3s/validate-sregym.sh
does, entering as the owner of the node's user namespace where it has one; see
fabric_command). Those three are enough for the node's view of processes (its
own procfs), for signals, and for its containerd socket (crictl). The network
and UTS namespaces are not entered: nothing here needs them. A node's power-off
(``docker pause``) is a freeze of its cgroup.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

DOCKER = "docker"
FABRIC = "fabric"

PROC = Path("/proc")
CGROUP_ROOT = Path("/sys/fs/cgroup")
# Where the task image keeps k3s's multicall binary (crictl, ctr); appended so
# the image's own tools win, as docker/userns-k3s/entrypoint.sh does.
K3S_BIN = os.environ.get("K3S_BIN", "/opt/k3s/bin")
CONTAINERD = "unix:///run/k3s/containerd/containerd.sock"
NODE_PATH = f"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:{K3S_BIN}:{K3S_BIN}/aux"
# Taints the node lifecycle controller set while the node was gone; it removes
# them itself once the kubelet reports Ready, but a re-created Node starts clean.
_LIFECYCLE_TAINTS = {"node.kubernetes.io/unreachable", "node.kubernetes.io/not-ready"}

_backends: dict[str, str] = {}
# Node objects saved when a fabric node is paused, to register it again (see reregister_node).
_saved_nodes: dict[str, dict] = {}


class NodeExecError(RuntimeError):
    """The node cannot be reached by either backend."""


# ---------------------------------------------------------------------------- backend choice
def _docker_node(node: str) -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "inspect", "--type", "container", "--format", "{{.Id}}", node],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def backend(node: str) -> str:
    """``docker`` for a KIND node container, ``fabric`` for a Harbor node; raises if neither."""
    if node in _backends:
        return _backends[node]
    if _docker_node(node):
        choice = DOCKER
    elif find_node_pid(node) is not None:
        choice = FABRIC
    else:
        raise NodeExecError(f"node {node} is neither a Docker container nor a k3s node process in this container")
    _backends[node] = choice
    return choice


def node_exec_available(node: str | None = None) -> bool:
    """Whether commands can run on ``node`` (on any node when ``None``)."""
    if node is not None:
        try:
            backend(node)
        except NodeExecError:
            return False
        return True
    return shutil.which("docker") is not None or (shutil.which("nsenter") is not None and bool(fabric_nodes()))


# ---------------------------------------------------------------------------- Harbor fabric
def _node_cgroup(node: str) -> re.Pattern:
    return re.compile(rf"(?:^|/)node-{re.escape(node)}(?:/|$)")


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def _status_field(status: str, field: str) -> list[str]:
    for line in status.splitlines():
        if line.startswith(field + ":"):
            return line.split()[1:]
    return []


def _is_node_init(pid_dir: Path, pattern: re.Pattern | None) -> bool:
    """PID 1 of a node's PID namespace (one level below ours), in a ``node-*`` cgroup (``pattern``'s node)."""
    status = _read(pid_dir / "status")
    if not status:
        return False
    nspid = _status_field(status, "NSpid")
    # Pods have their own PID namespace inside the node's, so three or more levels.
    if len(nspid) != 2 or nspid[-1] != "1":
        return False
    cgroups = _read(pid_dir / "cgroup") or ""
    paths = [line.split(":", 2)[2] for line in cgroups.splitlines() if line.count(":") >= 2]
    if pattern is None:
        return any(re.search(r"(?:^|/)node-[^/]+(?:/|$)", p) for p in paths)
    return any(pattern.search(p) for p in paths)


def _pids(proc: Path):
    try:
        entries = list(proc.iterdir())
    except OSError:
        return []
    return sorted((p for p in entries if p.name.isdigit()), key=lambda p: int(p.name))


def find_node_pid(node: str, proc: Path | None = None) -> int | None:
    """The PID (in our namespace) of ``node``'s k3s process, PID 1 of the node's PID namespace."""
    proc = proc or PROC
    pattern = _node_cgroup(node)
    for pid_dir in _pids(proc):
        if _is_node_init(pid_dir, pattern):
            return int(pid_dir.name)
    return None


def fabric_nodes(proc: Path | None = None) -> list[str]:
    """Names of the Harbor nodes running in this container."""
    proc = proc or PROC
    names = set()
    for pid_dir in _pids(proc):
        if _is_node_init(pid_dir, None):
            for line in (_read(pid_dir / "cgroup") or "").splitlines():
                match = re.search(r"(?:^|/)node-([^/]+)(?:/|$)", line.split(":", 2)[-1])
                if match:
                    names.add(match.group(1))
    return sorted(names)


def _node_pid(node: str) -> int:
    pid = find_node_pid(node)
    if pid is None:
        raise NodeExecError(f"no k3s process for node {node} (cgroup node-{node})")
    return pid


def _same_user_namespace(pid: int, proc: Path | None = None) -> bool:
    proc = proc or PROC
    try:
        return os.readlink(proc / "self/ns/user") == os.readlink(proc / str(pid) / "ns/user")
    except OSError:
        return False


def node_owner(node: str) -> int | None:
    """The uid that owns the node's user namespace (fabric.sh's ``sregym-<node>`` user), if it has one."""
    try:
        return pwd.getpwnam(f"sregym-{node}").pw_uid
    except KeyError:
        return None


def fabric_command(pid: int, argv: list[str], *, owner: int | None = None, same_userns: bool = False) -> list[str]:
    """``nsenter`` into the node's user, mount and PID namespaces, then run ``argv`` as the node's root.

    With a per-node user namespace (the Harbor task: fabric.sh gives each node
    one, owned by ``owner``), the task container's root cannot even open the
    node's /proc/<pid>/ns files: the node's processes are not dumpable to it
    and it lacks CAP_SYS_PTRACE. The namespace's owner has every capability in
    it, so nsenter runs as the owner, enters the user namespace and becomes its
    root (uid 0, the container's uid 0), with full capabilities there: enough
    to signal the node's processes and read their /proc/<pid>/syscall and root.
    Without one, container root enters with its own credentials.
    """
    env = [
        "env",
        f"PATH={NODE_PATH}",
        f"CONTAINER_RUNTIME_ENDPOINT={CONTAINERD}",
        f"IMAGE_SERVICE_ENDPOINT={CONTAINERD}",
    ]
    if owner is not None:
        become = ["setpriv", f"--reuid={owner}", f"--regid={owner}", "--clear-groups"]
        return [*become, "nsenter", "-t", str(pid), "-U", "-m", "-p", "--", *env, *argv]
    command = ["nsenter", "-t", str(pid)]
    if not same_userns:
        command += ["-U", "--preserve-credentials"]
    return [*command, "-m", "-p", "--", *env, *argv]


# ---------------------------------------------------------------------------- commands
def node_command(node: str, argv: list[str], *, interactive: bool = False) -> list[str]:
    """The local command line that runs ``argv`` on ``node`` (for ``Popen``); ``interactive`` keeps stdin."""
    if backend(node) == DOCKER:
        return ["docker", "exec", *(["-i"] if interactive else []), node, *argv]
    pid = _node_pid(node)
    owner = node_owner(node)
    return fabric_command(pid, argv, owner=owner, same_userns=owner is None and _same_user_namespace(pid))


def node_exec(
    node: str,
    argv: list[str],
    *,
    input: str | None = None,
    timeout: float | None = 60,
    check: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``argv`` on ``node``: ``docker exec [-i]`` on KIND, ``nsenter`` on Harbor. Text in and out."""
    return subprocess.run(
        node_command(node, argv, interactive=input is not None),
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


# ---------------------------------------------------------------------------- power off and on
def node_cgroup_path(node: str, proc: Path | None = None) -> str:
    """The node's cgroup (``.../node-<node>``) as this process's cgroup namespace sees it."""
    proc = proc or PROC
    pid = find_node_pid(node, proc)
    if pid is None:
        raise NodeExecError(f"no k3s process for node {node} (cgroup node-{node})")
    pattern = re.compile(rf"^(.*?/node-{re.escape(node)})(?:/|$)")
    for line in (_read(proc / str(pid) / "cgroup") or "").splitlines():
        if line.count(":") < 2:
            continue
        _, controllers, path = line.split(":", 2)
        match = pattern.match(path)
        # cgroup v2's single hierarchy, or v1's freezer.
        if match and (not controllers or "freezer" in controllers.split(",")):
            return match.group(1)
    raise NodeExecError(f"node {node} (pid {pid}) is not in a node-{node} cgroup")


def freeze_script(cgroup: str, frozen: bool) -> str:
    """Shell for ``unshare -m``: mount a writable cgroupfs at $1 and freeze or thaw ``cgroup`` there.

    The container's /sys/fs/cgroup is read-only, and fabric.sh's own writable
    mount is in a mount namespace the node's user namespace hides from us. A
    fresh mount in a private mount namespace is writable (fabric.sh does the
    same); cgroup v1 uses the freezer hierarchy.
    """
    rel = cgroup.lstrip("/")
    return (
        'if [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ]; then\n'
        '  mount -t cgroup2 cgroup2 "$1"\n'
        f'  echo {int(frozen)} > "$1/{rel}/cgroup.freeze"\n'
        "else\n"
        '  mount -t cgroup -o freezer cgroup "$1"\n'
        f'  echo {"FROZEN" if frozen else "THAWED"} > "$1/{rel}/freezer.state"\n'
        "fi\n"
    )


def _frozen(cgroup: str, frozen: bool) -> bool:
    """Whether the freeze or thaw is done (read-only views suffice)."""
    rel = cgroup.lstrip("/")
    events = _read(CGROUP_ROOT / rel / "cgroup.events")
    if events is not None:
        return f"frozen {int(frozen)}" in events.splitlines()
    state = (_read(CGROUP_ROOT / "freezer" / rel / "freezer.state") or "").strip()
    return state == ("FROZEN" if frozen else "THAWED")


def _freeze(node: str, frozen: bool, timeout: float = 30) -> subprocess.CompletedProcess:
    """Freeze (``docker pause``) or thaw (``docker unpause``) every process of a Harbor node."""
    args = ["freeze" if frozen else "thaw", node]
    try:
        cgroup = node_cgroup_path(node)
    except NodeExecError as error:
        return subprocess.CompletedProcess(args, 1, "", str(error))
    mountpoint = tempfile.mkdtemp(prefix="sregym-cgroup-")
    try:
        result = subprocess.run(
            ["unshare", "-m", "--propagation", "private", "sh", "-ec", freeze_script(cgroup, frozen), "sh", mountpoint],
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        os.rmdir(mountpoint)
    if result.returncode != 0:
        return subprocess.CompletedProcess(args, result.returncode, result.stdout, result.stderr)
    deadline = time.monotonic() + timeout
    while not _frozen(cgroup, frozen):
        if time.monotonic() > deadline:
            return subprocess.CompletedProcess(args, 1, "", f"node {node} not {args[0]}d after {timeout}s")
        time.sleep(0.1)
    return subprocess.CompletedProcess(args, 0, "", "")


def _get_node(node: str) -> dict | None:
    result = subprocess.run(["kubectl", "get", "node", node, "-o", "json"], capture_output=True, text=True, timeout=60)
    return json.loads(result.stdout) if result.returncode == 0 and result.stdout.strip() else None


def _checked(result: subprocess.CompletedProcess, check: bool) -> subprocess.CompletedProcess:
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    return result


def pause_node(node: str, *, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
    """Power the node off: ``docker pause`` on KIND, a freeze of its cgroup on Harbor (what docker pause does).

    On Harbor this also saves the Node object, so ``reregister_node`` can register it again.
    """
    if backend(node) == DOCKER:
        return subprocess.run(["docker", "pause", node], capture_output=True, text=True, timeout=timeout, check=check)
    saved = _get_node(node)
    if saved:
        _saved_nodes[node] = saved
    return _checked(_freeze(node, True), check)


def unpause_node(node: str, *, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
    """Power the node back on: ``docker unpause`` on KIND, a thaw of its cgroup on Harbor."""
    if backend(node) == DOCKER:
        return subprocess.run(["docker", "unpause", node], capture_output=True, text=True, timeout=timeout, check=check)
    return _checked(_freeze(node, False), check)


def registrable_node(saved: dict) -> dict:
    """A saved Node object as a new one: no identity, status or lifecycle taints."""
    node = json.loads(json.dumps(saved))
    node.pop("status", None)
    metadata = node.get("metadata", {})
    for key in (
        "uid",
        "resourceVersion",
        "creationTimestamp",
        "managedFields",
        "generation",
        "selfLink",
        "deletionTimestamp",
        "deletionGracePeriodSeconds",
    ):
        metadata.pop(key, None)
    spec = node.get("spec", {})
    if "taints" in spec:
        spec["taints"] = [t for t in spec["taints"] if t.get("key") not in _LIFECYCLE_TAINTS]
        if not spec["taints"]:
            del spec["taints"]
    return node


def reregister_node(node: str, *, timeout: float = 120) -> subprocess.CompletedProcess:
    """Have the node's kubelet register its deleted Node object again.

    KIND: ``systemctl restart kubelet``; a starting kubelet registers its Node.
    Harbor: the kubelet runs inside the node's ``k3s agent`` process, started
    once by node.sh under ``k3s init`` (PID 1 of the node's PID namespace), and
    nothing on the node would restart it (there is no systemd). Starting it again
    by hand would mean reproducing node.sh's mounts, environment and flags under
    a PID 1 that does not expect it. What the restart is for is the Node object,
    and that can be brought back directly: a running kubelet never registers again by itself, but it
    keeps updating its Node's status and lease, so the Node saved at
    ``pause_node`` is created again (spec, labels and annotations such as
    flannel's, without the old identity or status) and the kubelet resumes
    reporting into it. Nothing happens if the Node already exists.
    """
    if backend(node) == DOCKER:
        return subprocess.run(
            ["docker", "exec", node, "systemctl", "restart", "kubelet"], capture_output=True, text=True, timeout=timeout
        )
    args = ["reregister", node]
    if _get_node(node) is not None:
        return subprocess.CompletedProcess(args, 0, "already registered", "")
    saved = _saved_nodes.get(node)
    if not saved:
        return subprocess.CompletedProcess(args, 1, "", f"no saved Node object for {node} (was it paused here?)")
    result = subprocess.run(
        ["kubectl", "create", "-f", "-"],
        input=json.dumps(registrable_node(saved)),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return subprocess.CompletedProcess(args, result.returncode, result.stdout, result.stderr)
