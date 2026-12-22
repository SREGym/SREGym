"""Tests for writing and reading SREGym trajectories as ATIF v2 (trajectory.atif.jsonl)."""

import json
import shutil
from datetime import datetime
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
    """Drop empty fields and compare timestamps as times: v2 may write UTC as ``Z`` instead of ``+00:00``."""
    if isinstance(value, dict):
        return {
            k: (datetime.fromisoformat(v) if k == "timestamp" and isinstance(v, str) else _comparable(v))
            for k, v in value.items()
            if v is not None
        }
    if isinstance(value, list):
        return [_comparable(v) for v in value]
    return value


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "results" / "0629_1125" / "claudecode" / "service_port_conflict_hotel_reservation" / "run_1"
    run_dir.parent.mkdir(parents=True)
    shutil.copytree(FIXTURES / "claudecode_run", run_dir)
    return run_dir


@pytest.mark.parametrize("agent", sorted(AGENT_LOGS))
def test_v2_file_round_trip_loses_nothing(tmp_path, agent):
    payload = _v1_payload(agent)
    doc = atif_v2.to_v2(payload)
    path = tmp_path / atif_v2.V2_FILENAME

    atif.dump(doc, path)

    assert atif.validate_document(doc) == []
    assert _comparable(atif_v2.load_v1(path)) == _comparable(payload)


def test_written_file_marks_the_finished_run_completed(tmp_path):
    run_dir = _run_dir(tmp_path)

    out = postprocess.write_trajectory(run_dir)

    records = [json.loads(line) for line in out.read_text().splitlines()]
    trajectories = [r for r in records if r["type"] == "trajectory"]
    assert [t["trajectory"]["status"] for t in trajectories] == ["completed"]
    assert sum(r["type"] == "step" for r in records) == len(atif_v2.load_v1(out)["steps"])


def test_write_failure_is_logged_not_raised(tmp_path, monkeypatch):
    run_dir = _run_dir(tmp_path)

    def broken_dump(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(postprocess.atif, "dump", broken_dump)

    assert postprocess.write_trajectory(run_dir) is None
    assert not (run_dir / atif_v2.V2_FILENAME).exists()


def test_load_v1_rejects_a_v1_file(tmp_path):
    path = tmp_path / atif_v2.V2_FILENAME
    path.write_text(json.dumps(_v1_payload("codex")), encoding="utf-8")

    with pytest.raises((ValueError, atif.AtifError)):
        atif_v2.load_v1(path)
