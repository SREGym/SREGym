"""Tests for the ATIF v2 copy written next to trajectory.json."""

import json
import shutil
from pathlib import Path

import atif
import pytest

from atif_converter import convert
from sregym.traces import atif_v2, postprocess

FIXTURES = Path(__file__).parent / "fixtures"

# One raw log per agent adapter, as in tests/traces/test_convert.py.
AGENT_LOGS = {
    "claudecode": "claudecode_run/sessions/**/*.jsonl",
    "codex": "codex_run/sessions/**/*.jsonl",
    "copilot": "copilot_run_real/*.jsonl",
    "gemini": "gemini_run/sessions/**/*.jsonl",
    "opencode": "opencode_run/sessions/**/*.json",
    "stratus": "stratus_run/*.jsonl",
    "cloudthinker": "cloudthinker_run/*.json",
}


def _v1_payload(agent: str) -> dict:
    log = next(FIXTURES.glob(AGENT_LOGS[agent]))
    return convert(log, agent=agent).to_json_dict()


def _comparable(value):
    """Drop empty fields. v1 -> v2 -> v1 may write a timestamp in another format, so ignore its spelling."""
    if isinstance(value, dict):
        return {k: (None if k == "timestamp" else _comparable(v)) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_comparable(v) for v in value]
    return value


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "results" / "0629_1125" / "claudecode" / "service_port_conflict_hotel_reservation" / "run_1"
    run_dir.parent.mkdir(parents=True)
    shutil.copytree(FIXTURES / "claudecode_run", run_dir)
    return run_dir


@pytest.mark.parametrize("agent", sorted(AGENT_LOGS))
def test_v1_to_v2_and_back_loses_nothing(agent):
    payload = _v1_payload(agent)

    doc = atif_v2.to_v2(payload)
    back = atif.downgrade_to_v1(doc)[0].model_dump(mode="json", exclude_none=True)

    assert atif.validate_document(doc) == []
    assert _comparable(back) == _comparable(payload)


def test_written_file_marks_the_finished_run_completed(tmp_path):
    run_dir = _run_dir(tmp_path)

    postprocess.write_trajectory(run_dir)

    records = [json.loads(line) for line in (run_dir / "trajectory.atif.jsonl").read_text().splitlines()]
    trajectories = [r for r in records if r["type"] == "trajectory"]
    assert [t["trajectory"]["status"] for t in trajectories] == ["completed"]
    assert sum(r["type"] == "step" for r in records) == len(
        json.loads((run_dir / "trajectory.json").read_text())["steps"]
    )


def test_v2_failure_keeps_trajectory_json(tmp_path, monkeypatch):
    run_dir = _run_dir(tmp_path)

    def broken_dump(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(atif_v2.atif, "dump", broken_dump)

    out = postprocess.write_trajectory(run_dir)

    assert out == run_dir / "trajectory.json"
    assert out.exists()
    assert not (run_dir / "trajectory.atif.jsonl").exists()
