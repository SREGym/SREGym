"""Tests for the host-side postprocess walker."""

import csv
import shutil
from pathlib import Path

from sregym.traces import postprocess
from sregym.traces.atif_v2 import load_v2, root_entry, sregym_meta

FIXTURE_RUN = Path(__file__).parent / "fixtures" / "claudecode_run"
PROBLEM = "service_port_conflict_hotel_reservation"


def _make_results_tree(tmp_path: Path, *, run_names=("run_1",)) -> Path:
    results = tmp_path / "results"
    for run_name in run_names:
        run_dir = results / "0629_1125" / "claudecode" / PROBLEM / run_name
        run_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(FIXTURE_RUN, run_dir)
    return results


def _stage_attempt(results: Path, artifact_id: str) -> Path:
    """Reproduce what the driver leaves behind when finalization fails."""
    staged = results / "0629_1125" / postprocess.STAGING_DIRNAME / "claudecode" / artifact_id
    staged.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(FIXTURE_RUN, staged)
    return staged


def _write_results_csv(results: Path, rows: list[dict]) -> Path:
    csv_path = results / "0629_1125" / "claudecode" / PROBLEM / f"{PROBLEM}_claudecode_results.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fields = sorted({key for row in rows for key in row})
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return csv_path


def test_postprocess_tree_writes_atif_v2(tmp_path):
    results = _make_results_tree(tmp_path, run_names=("run_1", "run_2"))
    written = postprocess.postprocess(results)
    assert len(written) == 2
    for out in written:
        assert out.name == "trajectory.atif.jsonl"
        assert sregym_meta(load_v2(out))["problem_id"] == PROBLEM


def test_postprocess_recovers_an_attempt_that_never_published(tmp_path):
    # Attempt 1 published; attempt 2's finalization failed, so it has no run_2
    # directory and a walk by directory name alone would silently drop it.
    results = _make_results_tree(tmp_path)
    staged = _stage_attempt(results, "anon_0123456789abcdef")
    unrelated = _stage_attempt(results, "anon_fedcba9876543210")
    _write_results_csv(
        results,
        [
            {"problem_id": PROBLEM, "attempt": "1"},
            {
                "problem_id": PROBLEM,
                "attempt": "2",
                "artifact_finalization_failed": "True",
                # Recorded relative to the campaign's working directory, which
                # is not this process's: the tail is what identifies the dir.
                "artifact_staging_path": f"results/0629_1125/.runtime/claudecode/{staged.name}",
            },
        ],
    )

    written = postprocess.postprocess(results)

    published = results / "0629_1125" / "claudecode" / PROBLEM / "run_1" / "trajectory.atif.jsonl"
    assert set(written) == {published, staged / "trajectory.atif.jsonl"}
    # A staging directory no results row names stays untouched.
    assert not (unrelated / "trajectory.atif.jsonl").exists()

    doc = load_v2(staged / "trajectory.atif.jsonl")
    assert root_entry(doc).trajectory.status is None
    meta = sregym_meta(doc)
    assert meta["problem_id"] == PROBLEM
    assert meta["run"] == 2
    assert meta["results_path"] == f"0629_1125/claudecode/{PROBLEM}/run_2"


def test_postprocess_of_one_run_dir_stays_inside_it(tmp_path):
    # The single-run invocation must not wander up into the campaign's staging
    # root and convert an unrelated attempt.
    results = _make_results_tree(tmp_path)
    staged = _stage_attempt(results, "anon_0123456789abcdef")
    _write_results_csv(
        results,
        [
            {
                "problem_id": PROBLEM,
                "attempt": "2",
                "artifact_staging_path": f"results/0629_1125/.runtime/claudecode/{staged.name}",
            }
        ],
    )
    run_dir = results / "0629_1125" / "claudecode" / PROBLEM / "run_1"

    assert postprocess.postprocess(run_dir) == [run_dir / "trajectory.atif.jsonl"]
    assert not (staged / "trajectory.atif.jsonl").exists()


def test_postprocess_ignores_rows_without_a_staging_path(tmp_path):
    results = _make_results_tree(tmp_path)
    staged = _stage_attempt(results, "anon_0123456789abcdef")
    _write_results_csv(results, [{"problem_id": PROBLEM, "attempt": "1", "artifact_staging_path": ""}])

    written = postprocess.postprocess(results)

    assert written == [results / "0629_1125" / "claudecode" / PROBLEM / "run_1" / "trajectory.atif.jsonl"]
    assert not (staged / "trajectory.atif.jsonl").exists()


def test_postprocess_is_idempotent(tmp_path):
    results = _make_results_tree(tmp_path)
    first = postprocess.postprocess(results)
    out = first[0]
    bytes_first = out.read_bytes()
    second = postprocess.postprocess(results)
    assert second == first
    assert out.read_bytes() == bytes_first


def test_postprocess_skips_unconvertible_run(tmp_path):
    # A run dir with no sessions/ must be skipped without raising.
    results = tmp_path / "results"
    empty_run = results / "0629_1125" / "claudecode" / "kubelet_crash" / "run_1"
    empty_run.mkdir(parents=True)
    (empty_run / "driver.log").write_text("nothing useful")
    written = postprocess.postprocess(results)
    assert written == []
    assert not (empty_run / "trajectory.atif.jsonl").exists()


def test_write_trajectory_single_published_dir(tmp_path):
    # Mirrors the call main.py makes right after finalize_and_publish:
    # write_trajectory(published_run_dir) writes trajectory.atif.jsonl, non-fatally.
    results = _make_results_tree(tmp_path)
    run_dir = results / "0629_1125" / "claudecode" / "service_port_conflict_hotel_reservation" / "run_1"
    out = postprocess.write_trajectory(run_dir)
    assert out == run_dir / "trajectory.atif.jsonl"
    assert out.exists()
    assert not (run_dir / "trajectory.json").exists()
    assert root_entry(load_v2(out)).steps


def test_write_trajectory_survives_value_error(tmp_path):
    # A path whose leaf is not run_<n> makes parse_run_path raise ValueError,
    # which write_trajectory catches and returns None.
    run_dir = tmp_path / "results" / "b" / "claudecode" / "p" / "not_a_run"
    run_dir.mkdir(parents=True)
    assert postprocess.write_trajectory(run_dir) is None


def test_write_trajectory_survives_unexpected_exception(tmp_path, monkeypatch):
    # A non-ValueError exception (e.g. TypeError deep in the adapter) must NOT
    # propagate — this is the whole reason write_trajectory is called from the
    # run pipeline. Inject a real exception into convert.convert_run.
    from sregym.traces import convert

    run_dir = tmp_path / "results" / "b" / "claudecode" / "p_hotel_reservation" / "run_1"
    run_dir.mkdir(parents=True)

    def _boom(_run_dir, _info=None, *, outcome=None):
        raise TypeError("synthetic corruption")

    monkeypatch.setattr(convert, "convert_run", _boom)
    assert postprocess.write_trajectory(run_dir) is None
