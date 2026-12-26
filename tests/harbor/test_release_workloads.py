"""Checks for the three stateful workloads added in Harbor revision 6."""

import json
import runpy
import tarfile
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.oracles.airport_meal_clearing_mitigation import AirportMealClearingOracle
from sregym.conductor.oracles.apps.metering.corrections_handoff import MeteringOracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.problems.shuffle_scale_out import ShuffleMitigation
from sregym.harbor.adapter import SREGymAdapter, inspect_problems
from sregym.harbor.backend import ConductorSession


@pytest.mark.parametrize(
    "problem_id,oracle_type,reason",
    [
        ("airport_meal_clearing", AirportMealClearingOracle, "receipt_payment_mismatch"),
        ("metering_corrections_handoff", MeteringOracle, "usage_entered_twice"),
        ("shuffle_scale_out", ShuffleMitigation, "unsettled_order_history"),
    ],
)
def test_fault_check_needs_application_evidence_and_preserves_terminal_grade(problem_id, oracle_type, reason):
    # A full evaluation here would post the departure file, run billing, or
    # stop the live order probe before the agent sees the incident.
    problem = SimpleNamespace(app=Mock(), airport_meal_expected=object())
    oracle = problem.mitigation_oracle = oracle_type(problem)
    oracle.evaluate = Mock(side_effect=AssertionError("premature terminal evaluation"))
    session = ConductorSession(problem_id, advertise_host="localhost", proxy_port=0, steady_state_s=0)
    session.conductor = SimpleNamespace(problem=problem)
    assert session.terminal_evaluation_only
    if oracle_type is AirportMealClearingOracle:
        oracle.departure_outcomes = Mock(
            side_effect=[
                {"flight": {"success": False, "reason": "airport_meal_probe_error"}},
                {"flight": {"success": False, "reason": reason}},
            ]
        )
    elif oracle_type is MeteringOracle:
        oracle.check_duplicate_usage = Mock(
            side_effect=[[oracle.fail("duplicate_usage_missing")], [oracle.fail(reason)]]
        )
    else:
        problem.app.helper.side_effect = [
            {"success": True},
            {
                "success": False,
                "overbooked_units": 1,
                "reasons": {"cancellation": 1},
                "history_interactions": [{"excess_after_cancellation": 1}],
            },
        ]
    with pytest.raises(RuntimeError):
        session.check_fault()
    verdict = session.check_fault()
    assert verdict["success"] is False
    assert verdict["reason"] == reason
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    oracle.evaluate.assert_not_called()
    if oracle_type is ShuffleMitigation:
        assert all(c.args == ("check",) for c in problem.app.helper.call_args_list)


@pytest.mark.parametrize(
    "problem_id,memory,storage",
    [
        ("airport_meal_clearing", 28672, 51200),
        ("metering_corrections_handoff", 24576, 40960),
        ("shuffle_scale_out", 24576, 40960),
    ],
)
def test_r6_workload_builds_and_budgets(tmp_path, problem_id, memory, storage):
    (info,) = inspect_problems([problem_id]).eligible
    task = SREGymAdapter(tmp_path).generate_task(info)
    cfg = tomllib.loads((task / "task.toml").read_text())
    env = cfg["environment"]
    assert (env["cpus"], env["memory_mb"], env["storage_mb"]) == (12, memory, storage)
    assert cfg["agent"]["timeout_sec"] == 1800
    build = (task / "environment/Dockerfile").read_text()
    if problem_id == "airport_meal_clearing":
        assert "MEAL_BUILD_DISPATCH=1 bash stream/build.sh" in build
    elif problem_id == "shuffle_scale_out":
        assert "paid reservations" in (task / "instruction.md").read_text()
        assert "from=runtime" in build and "from=helper" in build
        for source in ("go.sum", "cmd/order-api/main.go", "harness.py", "provider.py", "bundle_images.py"):
            assert (task / "environment" / source).is_file()
    else:
        assert "bundle_images" not in build and "MEAL_BUILD" not in build

    larger = SREGymAdapter(tmp_path / "larger", cpus=16, memory_mb=32768, storage_mb=65536).generate_task(info)
    env = tomllib.loads((larger / "task.toml").read_text())["environment"]
    assert (env["cpus"], env["memory_mb"], env["storage_mb"]) == (16, 32768, 65536)


def test_shuffle_worker_archive_keeps_existing_images(tmp_path):
    script = Path(__file__).resolve().parents[2] / "docker/apps/shuffle/bundle_images.py"
    bundle = runpy.run_path(str(script))["bundle"]

    root = tmp_path / "image"
    root.mkdir()
    (root / "file").write_bytes(b"workload")
    preload = tmp_path / "preload"
    preload.mkdir()
    (preload / "workers.tar").write_bytes(b"existing")
    bundle(preload, {"example/orders:v1": root}, "amd64")
    assert (preload / "workers.tar").read_bytes() == b"existing"
    with tarfile.open(preload / "workers-shuffle.tar") as tar:
        (entry,) = json.load(tar.extractfile("manifest.json"))
        assert entry["RepoTags"] == ["example/orders:v1"]
        assert json.load(tar.extractfile(entry["Config"]))["architecture"] == "amd64"
        with tarfile.open(fileobj=tar.extractfile(entry["Layers"][0])) as layer:
            assert layer.extractfile("file").read() == b"workload"
