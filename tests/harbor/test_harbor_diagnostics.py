"""The CI summary shows both kinds of cluster diagnostics."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "harbor_diagnostics.sh"


def test_full_cluster_diagnostics_are_printed_only_in_logs_mode(tmp_path):
    trial = tmp_path / "job" / "trial with spaces"
    trial.mkdir(parents=True)
    (trial / "environment.txt").write_text("summary: cluster failed\n")
    start_diagnostics = "kubeconfig missing\n" + "other diagnostic\n" * 75
    (trial / "cluster-diag.txt").write_text(start_diagnostics)
    (trial / "cluster-state.txt").write_text("backend cluster state\n")
    (trial / "node-control-plane.log").write_text("start of node log\n" + "node log record\n" * 75)

    def summary(*flags):
        return subprocess.run(["bash", SCRIPT, tmp_path, *flags], check=True, capture_output=True, text=True).stdout

    compact = summary()
    assert "summary: cluster failed" in compact
    assert "cluster-diag.txt" not in compact
    assert "cluster-state.txt" not in compact

    detailed = summary("--logs")
    assert "summary: cluster failed" in detailed
    assert "== job/trial with spaces/cluster-diag.txt" in detailed
    assert start_diagnostics in detailed
    assert "backend cluster state" in detailed
    assert "node log record" in detailed
    assert "start of node log" not in detailed
