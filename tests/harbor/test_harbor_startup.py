"""Exercise Harbor's startup script without a cluster or system writes."""

import json
import os
import subprocess
from pathlib import Path

import pytest

# These tests run the startup script against stub kubectl scripts on PATH.
pytestmark = pytest.mark.stub_cluster_commands

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def startup(tmp_path):
    commands = tmp_path / "bin"
    commands.mkdir()

    def stub(name, body):
        executable = commands / name
        executable.write_text(f"#!/bin/bash\nset -eu\n{body}\n")
        executable.chmod(0o755)
        return executable

    kubeconfig = tmp_path / "k3s" / "k3s.yaml"
    kubeconfig.parent.mkdir()
    (tmp_path / "node-control-plane.log").write_text("test node log\n")
    (tmp_path / "problem").write_text("test-problem\n")
    stop = tmp_path / "stop-launcher"
    entrypoint = stub(
        "entrypoint.sh",
        """
if [ "$MODE" = before-config ]; then exit 42; fi
printf 'test kubeconfig\\n' > "$TEST_KUBECONFIG"
# Wait for the test to release us or exit after a bounded wait.
for attempt in $(seq 1 400); do
    [ ! -e "$TEST_STOP" ] || exit 42
    sleep 0.01
done
""",
    )
    stub("stat", "echo fake-cgroup-type")  # Do not touch the host cgroup.
    stub("cat", 'if [[ $1 == /proc/sys/fs/inotify/max_user_instances ]]; then echo 1024; else exec /bin/cat "$@"; fi')
    stub("python3", "exit 0")  # The image-pull proxy is outside this test.
    stub("python", 'printf \'%s\\n\' "$*" > "$TEST_BACKEND"')
    stub("dmesg", "echo 'test kernel diagnostic'")
    stub(
        "kubectl",
        """
case "$*" in
    *'get nodes --no-headers'*)
        printf '%s\\n' "$*" >> "$TEST_REQUESTS"
        printf 'control-plane Ready\\nworker Ready\\nworker2 Ready\\n'
        if [[ $MODE == healthy || $MODE == partial-response ]]; then
            echo 'worker3 Ready'
        else
            echo 'worker3 NotReady'
        fi
        if [[ $MODE == after-config || $MODE == partial-response ]]; then
            touch "$TEST_STOP"
        fi
        [[ $MODE != partial-response ]]
        ;;
    'get node kind-control-plane '*) : ;;
    *) echo 'test kubectl diagnostics' ;;
esac
""",
    )

    # Keep the control flow, but redirect absolute paths and shorten the waits.
    source = (ROOT / "docker/harbor/start.sh").read_text()
    for path, substitute in {
        ". /etc/profile.d/sregym-env.sh": ":",
        "/var/lib/rancher/k3s/nodes/kind-control-plane/etc-rancher/k3s/k3s.yaml": str(kubeconfig),
        "/var/lib/rancher": str(tmp_path / "var-rancher"),
        "/run/sregym": str(tmp_path / "shared"),
        "/sregym-harbor": str(tmp_path / "out"),
        "/root/.kube": str(tmp_path / "root-kube"),
        "/var/log/node-": str(tmp_path / "node-"),
        "/usr/local/lib/userns-k3s/entrypoint.sh": str(entrypoint),
        "/opt/sregym": str(tmp_path),
        "/etc/sregym/problem": str(tmp_path / "problem"),
        "/etc/sregym/steady-state-seconds": str(tmp_path / "steady-state-seconds"),
        "sleep 2": "sleep 0.02",
        "sleep 3": "sleep 0.02",
        "timeout 300 bash": "timeout 1 bash",
    }.items():
        source = source.replace(path, substitute)

    def run(mode):
        try:
            return subprocess.run(
                ["bash", "-c", source],
                env={
                    **os.environ,
                    "PATH": f"{commands}:{os.environ['PATH']}",
                    "MODE": mode,
                    "TEST_KUBECONFIG": str(kubeconfig),
                    "TEST_STOP": str(stop),
                    "TEST_REQUESTS": str(tmp_path / "requests"),
                    "TEST_BACKEND": str(tmp_path / "backend"),
                },
                capture_output=True,
                text=True,
                timeout=5,
            )
        finally:
            stop.touch()

    return run


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("before-config", "before kubeconfig appeared"),
        ("after-config", "before all four nodes became Ready"),
        ("partial-response", "before all four nodes became Ready"),
    ],
)
def test_launcher_exit_fails_before_the_timeout_and_preserves_diagnostics(startup, tmp_path, mode, message):
    result = startup(mode)
    logs = tmp_path / "out" / "logs"
    start_log = (logs / "start.log").read_text()
    assert result.returncode == 1, start_log  # 124 would mean we waited for the deadline.
    assert "Cluster entrypoint (pid " in start_log and message in start_log
    assert (tmp_path / "shared" / "state").read_text().strip() == "failed"
    assert json.loads((tmp_path / "shared" / "status.json").read_text())["state"] == "failed"
    assert (logs / "node-control-plane.log").read_text() == "test node log\n"
    assert "test kernel diagnostic" in (logs / "cluster-diag.txt").read_text()
    assert not (tmp_path / "backend").exists()
    if mode == "before-config":
        assert not (tmp_path / "requests").exists()
    else:
        assert "--request-timeout=5s" in (tmp_path / "requests").read_text()


def test_live_launcher_with_unready_nodes_still_times_out(startup, tmp_path):
    assert startup("unready").returncode == 124
    assert (tmp_path / "shared" / "state").read_text().strip() == "failed"
    assert not (tmp_path / "backend").exists()


def test_four_ready_nodes_start_the_backend(startup, tmp_path):
    assert startup("healthy").returncode == 0
    assert "-m sregym.harbor.backend" in (tmp_path / "backend").read_text()
    assert not (tmp_path / "shared" / "state").exists()
