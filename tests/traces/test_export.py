"""The exporter exists to make runs comparable, so that is what these check.

The load-bearing columns are ``offset_s`` and ``step_frac``: without them two
runs sit on different parts of an absolute time axis and cannot be overlaid.
Everything else is bookkeeping.
"""

import contextlib
import csv
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from functools import partial
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from atif.v2 import (
    Action,
    AgentMetadata,
    ContentPart,
    ModelMetadata,
    Step,
    StepMetrics,
    Trajectory,
    TrajectoryWithSteps,
)

from atif_converter.adapters._v2 import build_document
from sregym.traces import atif_v2, export, store


def _doc(trajectory_id, steps, *, agent="stratus", model="opus", problem="p", batch="b1", run=1, cost=None):
    """A stored-shape v2 document for one run."""
    meta = {"problem_id": problem, "run": run, "results_path": f"{batch}/{agent}/{problem}/run_{run}"}
    doc = build_document(
        steps,
        agent=AgentMetadata(name=agent, model=ModelMetadata(name=model)),
        trajectory_id=trajectory_id,
        extensions={atif_v2.SREGYM_EXTENSION: {**meta, "application": "hotel-reservation", "submitted": True}},
        totals={"total_cost_usd": cost} if cost is not None else None,
    )
    return doc


def _make_db(path, runs):
    """Build a traces.db through the real store from the given synthetic runs."""
    for r in runs:
        steps = []
        for i, s in enumerate(r["steps"], start=1):
            actions = [
                Action(action_id=f"tc{i}-{seq}", name=tool, arguments={"a": 1})
                for seq, tool in enumerate(s.get("tools", []), start=1)
            ]
            steps.append(
                Step(
                    step_id=i,
                    source=s.get("source", "agent"),
                    start_time=s["ts"],
                    content=[ContentPart(type="text", text=s.get("msg", "hi"))],
                    actions=actions,
                    metrics=StepMetrics(
                        input_tokens=s.get("pt", 0), output_tokens=s.get("ct", 0), cost_usd=s.get("cost")
                    ),
                )
            )
        store.upsert(
            _doc(
                r["id"],
                steps,
                agent=r.get("agent", "stratus"),
                problem=r["problem"],
                run=r.get("run", 1),
                cost=r.get("cost", 1.0),
            ),
            path,
        )
    return path


@pytest.fixture
def db(tmp_path):
    """Two runs of the same problem, hours apart and of different lengths.

    That is the comparison case: absolute times differ, step counts differ.
    """
    return _make_db(
        tmp_path / "traces.db",
        [
            {
                "id": "traj-a",
                "problem": "wrong_selector",
                "run": 1,
                "steps": [
                    {"ts": "2026-09-01T10:00:00.000Z", "pt": 100, "ct": 10, "tools": ["get_logs"]},
                    {"ts": "2026-09-01T10:00:30.000Z", "pt": 200, "ct": 20},
                    {"ts": "2026-09-01T10:01:00.000Z", "pt": 300, "ct": 30, "tools": ["kubectl", "submit"]},
                ],
            },
            {
                "id": "traj-b",
                "problem": "wrong_selector",
                "run": 2,
                "steps": [
                    {"ts": "2026-09-01T18:00:00.000Z", "pt": 50, "ct": 5},
                    {"ts": "2026-09-01T18:00:20.000Z", "pt": 60, "ct": 6},
                ],
            },
        ],
    )


def _rows(db, table, **kw):
    return list(export.iter_rows(db, table, **kw))


def test_runs_table_has_one_row_per_trajectory(db):
    rows = _rows(db, "runs")
    assert len(rows) == 2
    assert {r["trajectory_id"] for r in rows} == {"traj-a", "traj-b"}


def test_run_summary_does_not_count_a_subagent_as_an_attempt(tmp_path):
    doc = _doc("run-a", [Step(step_id=1, source="agent")], problem="fault")
    doc.trajectories.append(
        TrajectoryWithSteps(
            trajectory_id="worker",
            trajectory=Trajectory(parent_trajectory_id="run-a", agent=AgentMetadata(name="helper")),
            steps=[Step(step_id=1, source="agent")],
        )
    )
    db = tmp_path / "traces.db"
    store.upsert(doc, db)

    assert _rows(db, "runs") == _rows(db, "runs", problem="fault")
    assert [row["trajectory_id"] for row in _rows(db, "runs")] == ["run-a"]


def test_detail_exports_keep_subagents_separate_and_filter_by_run(tmp_path):
    db = tmp_path / "traces.db"
    for root_id, problem, action in (("run-a", "fault-a", "search"), ("run-b", "fault-b", "inspect")):
        doc = _doc(root_id, [Step(step_id=1, source="agent")], problem=problem)
        doc.trajectories.append(
            TrajectoryWithSteps(
                trajectory_id="worker",
                trajectory=Trajectory(parent_trajectory_id=root_id, agent=AgentMetadata(name="helper")),
                steps=[Step(step_id=1, source="agent", actions=[Action(action_id="call-1", name=action)])],
            )
        )
        store.upsert(doc, db)

    child_steps = [row for row in _rows(db, "steps") if row["trajectory_id"] == "worker"]
    assert {row["root_trajectory_id"]: row["action_names"] for row in child_steps} == {
        "run-a": "search",
        "run-b": "inspect",
    }
    assert len({row["run_key"] for row in child_steps}) == 2
    (tool,) = _rows(db, "tools", problem="fault-a", agent="stratus", model="opus")
    assert (tool["root_trajectory_id"], tool["trajectory_id"], tool["name"]) == ("run-a", "worker", "search")
    assert all(row["action_count"] == 0 for row in _rows(db, "runs"))


def test_subagent_keys_are_distinct_when_ids_contain_slashes(tmp_path):
    db = tmp_path / "collision.db"
    pairs = [("a/b", "c"), ("a", "b/c"), ("a%2Fb", "c")]
    for root_id, child_id in pairs:
        doc = _doc(root_id, [Step(step_id=1, source="agent")])
        doc.trajectories.append(
            TrajectoryWithSteps(
                trajectory_id=child_id,
                trajectory=Trajectory(parent_trajectory_id=root_id, agent=AgentMetadata(name="helper")),
                steps=[Step(step_id=1, source="agent")],
            )
        )
        store.upsert(doc, db)

    keys = {
        (row["root_trajectory_id"], row["trajectory_id"]): row["run_key"]
        for row in _rows(db, "steps")
        if row["root_trajectory_id"] != row["trajectory_id"]
    }
    assert set(keys) == set(pairs)
    assert len(set(keys.values())) == len(pairs)


def test_export_subagent_key_cannot_match_a_root_key(tmp_path):
    db = tmp_path / "root-and-child.db"
    doc = _doc("run1", [Step(step_id=1, source="agent")])
    doc.trajectories.append(
        TrajectoryWithSteps(
            trajectory_id="abcd",
            trajectory=Trajectory(parent_trajectory_id="run1", agent=AgentMetadata(name="helper")),
            steps=[Step(step_id=1, source="agent")],
        )
    )
    separate_root = build_document(
        [Step(step_id=1, source="agent")],
        agent=AgentMetadata(name="helper"),
        trajectory_id="abcd",
        extensions={atif_v2.SREGYM_EXTENSION: {"run": 1}},
    )
    store.upsert(doc, db)
    store.upsert(separate_root, db)
    rows_with_abcd = [row for row in _rows(db, "steps") if row["trajectory_id"] == "abcd"]
    assert len(rows_with_abcd) == 2
    assert len({row["run_key"] for row in rows_with_abcd}) == 2


def test_run_keys_do_not_collide_for_shared_uuid_prefixes(tmp_path):
    db = tmp_path / "run-key.db"
    for tid in ("019f5e73-0010-7000-9000-000000000001", "019f5e73-0020-7000-9000-000000000002"):
        store.upsert(_doc(tid, [Step(step_id=1, source="agent")]), db)
    rows = _rows(db, "runs")
    assert len({row["run_key"] for row in rows}) == len(rows) == 2


def test_run_duration_spans_first_to_last_step(db):
    a = next(r for r in _rows(db, "runs") if r["trajectory_id"] == "traj-a")
    assert a["duration_s"] == pytest.approx(60.0)
    assert a["first_step_ts"].startswith("2026-09-01T10:00:00")


def test_run_key_is_readable_and_unique(db):
    """It becomes the series label in a plot, so it has to be legible."""
    keys = [r["run_key"] for r in _rows(db, "runs")]
    assert all("wrong_selector" in k and "stratus" in k for k in keys)
    assert len(set(keys)) == 2


def test_offset_s_is_relative_to_each_run_own_start(db):
    """The point of the whole exercise: runs 8 hours apart both start at 0."""
    steps = _rows(db, "steps")
    a = [s["offset_s"] for s in steps if s["trajectory_id"] == "traj-a"]
    b = [s["offset_s"] for s in steps if s["trajectory_id"] == "traj-b"]
    assert a == [0.0, 30.0, 60.0]
    assert b == [0.0, 20.0]


def test_step_frac_spans_zero_to_one_regardless_of_length(db):
    steps = _rows(db, "steps")
    for tid in ("traj-a", "traj-b"):
        fracs = [s["step_frac"] for s in steps if s["trajectory_id"] == tid]
        assert fracs[0] == 0.0
        assert fracs[-1] == 1.0


def test_cumulative_tokens_are_monotonic_and_match_the_total(db):
    steps = [s for s in _rows(db, "steps") if s["trajectory_id"] == "traj-a"]
    cum = [s["cum_input_tokens"] for s in steps]
    assert cum == sorted(cum)
    run = next(r for r in _rows(db, "runs") if r["trajectory_id"] == "traj-a")
    assert cum[-1] == run["total_input_tokens"]


def test_null_per_step_cost_stays_zero_rather_than_being_invented(db):
    """Real databases have no per-step cost; we must not synthesise it."""
    steps = [s for s in _rows(db, "steps") if s["trajectory_id"] == "traj-a"]
    assert all(s["cum_cost_usd"] == 0 for s in steps)


def test_tools_table_has_one_row_per_call(db):
    tools = _rows(db, "tools")
    assert len(tools) == 3  # get_logs, kubectl, submit
    assert {t["name"] for t in tools} == {"get_logs", "kubectl", "submit"}
    # Tool calls carry the run-relative offset so they can be pinned on a timeline.
    assert all(t["offset_s"] is not None for t in tools)


def test_steps_carry_pipe_joined_tool_names(db):
    steps = _rows(db, "steps")
    multi = next(s for s in steps if s["action_count"] == 2)
    assert multi["action_names"] == "kubectl|submit"


def test_run_summary_counts_distinct_tools(db):
    a = next(r for r in _rows(db, "runs") if r["trajectory_id"] == "traj-a")
    assert a["action_count"] == 3
    assert a["distinct_action_count"] == 3


def test_action_projection_does_not_read_tool_results(db):
    with export._snapshot(db) as conn:
        action, *_ = export._actions_for(conn, 1)
    assert set(action.keys()) == {"seq", "name", "action_id", "errored", "arguments_json"}


def test_filters_narrow_the_export(db):
    assert len(_rows(db, "runs", problem="wrong_selector")) == 2
    assert len(_rows(db, "runs", problem="nope")) == 0
    assert len(_rows(db, "runs", agent="stratus")) == 2
    assert len(_rows(db, "runs", agent="claudecode")) == 0


def test_unknown_table_is_rejected(db):
    with pytest.raises(ValueError, match="Unknown table"):
        list(export.iter_rows(db, "bananas"))


def test_written_csv_has_declared_stable_columns(db):
    """Unlike the results CSV, the header must not depend on the data."""
    buf = io.StringIO()
    export.write_table(db, "steps", buf)
    header = next(csv.reader(io.StringIO(buf.getvalue())))
    assert header == list(export.STEP_COLUMNS)


def test_tsv_delimiter(db):
    buf = io.StringIO()
    export.write_table(db, "runs", buf, delimiter="\t")
    assert "\t" in buf.getvalue().splitlines()[0]


def test_export_does_not_modify_the_database(db):
    before = db.read_bytes()
    for table in export.TABLES:
        list(export.iter_rows(db, table))
    assert db.read_bytes() == before


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_export_uses_one_snapshot_and_does_not_block_reingest(db, journal_mode):
    with sqlite3.connect(db) as conn:
        assert conn.execute(f"PRAGMA journal_mode = {journal_mode}").fetchone()[0] == journal_mode.lower()

    replacement = _doc(
        "traj-b",
        [Step(step_id=1, source="agent", metrics=StepMetrics(input_tokens=999))],
        problem="wrong_selector",
        run=2,
    )
    with contextlib.closing(export.iter_rows(db, "runs")) as rows:
        assert next(rows)["trajectory_id"] == "traj-a"
        store.upsert(replacement, db)
        (row,) = rows

    assert (row["trajectory_id"], row["num_steps"], row["total_input_tokens"], row["duration_s"]) == (
        "traj-b",
        2,
        110,
        20.0,
    )
    fresh = next(row for row in _rows(db, "runs") if row["trajectory_id"] == "traj-b")
    assert (fresh["num_steps"], fresh["total_input_tokens"]) == (1, 999)


def test_snapshot_is_removed_when_export_iterator_closes(db, tmp_path, monkeypatch):
    monkeypatch.setattr(export, "TemporaryDirectory", partial(TemporaryDirectory, dir=tmp_path))
    with contextlib.closing(export.iter_rows(db, "runs")) as rows:
        assert next(rows)
        assert len(list(tmp_path.glob("sregym-trace-export-*/snapshot.db"))) == 1
    assert not list(tmp_path.glob("sregym-trace-export-*"))


def test_snapshot_abandons_a_copy_that_keeps_restarting(monkeypatch):
    ticks = iter((0, 1, 2, 3, 4, 5))
    monkeypatch.setattr(export, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(export, "_SNAPSHOT_STALL_SECONDS", 3)

    class RestartingBackup:
        def backup(self, snapshot, *, pages, progress):
            for remaining in (8, 4, 9, 8, 7):
                progress(sqlite3.SQLITE_OK, remaining, 10)

    with pytest.raises(TimeoutError, match="snapshot stalled"):
        export._copy_snapshot(RestartingBackup(), None)


@pytest.mark.parametrize("exit_mode", ["complete", "error", "early_close"])
def test_export_closes_connection(db, monkeypatch, exit_mode):
    conn = export._connect(db)
    monkeypatch.setattr(export, "_connect", lambda _: conn)
    rows = export.iter_rows(db, "runs")
    try:
        if exit_mode == "error":
            conn.set_authorizer(lambda *_: sqlite3.SQLITE_DENY)
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                next(rows)
        elif exit_mode == "early_close":
            next(rows)
            rows.close()
        else:
            list(rows)

        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            conn.execute("SELECT 1")
    finally:
        rows.close()
        conn.close()


def test_cli_requires_a_table_for_stdout(db, capsys):
    with pytest.raises(SystemExit):
        export.main(["--db", str(db), "--stdout"])


def test_cli_writes_all_three_tables(db, tmp_path, capsys):
    out = tmp_path / "out"
    assert export.main(["--db", str(db), "--out-dir", str(out)]) == 0
    for table in export.TABLES:
        assert (out / f"{table}.csv").exists()
    assert len(list(csv.DictReader(io.StringIO((out / "runs.csv").read_text())))) == 2


def test_cli_rejects_overlapping_publication(db, tmp_path, monkeypatch, capsys):
    out = tmp_path / "reports"
    args = ["--db", str(db), "--out-dir", str(out)]
    assert export.main(args) == 0
    original = type(out).replace
    tried = False

    def publish(self, target):
        nonlocal tried
        if not tried:
            tried = True
            with pytest.raises(SystemExit) as error:
                export.main([*args, "--problem", "different-filter"])
            assert error.value.code == 2
            assert "Another export" in capsys.readouterr().err
        return original(self, target)

    monkeypatch.setattr(type(out), "replace", publish)
    assert export.main(args) == 0
    assert tried
    assert len(list(csv.DictReader(io.StringIO((out / "runs.csv").read_text())))) == 2


def test_export_preserves_group_and_acl_attributes(db, tmp_path):
    if not hasattr(os, "listxattr"):
        pytest.skip("requires xattr support")
    out = tmp_path / "reports"
    out.mkdir()
    report = out / "runs.csv"
    report.write_text("before\n")
    group = next((group for group in os.getgroups() if group != os.getegid()), None)
    if group is not None:
        os.chown(report, -1, group)
    report.chmod(0o640)
    try:
        os.setxattr(report, "user.trace-owner", b"test")
    except OSError as exc:
        pytest.skip(f"filesystem does not support test xattrs: {exc}")
    original = report.stat()
    assert export.main(["--db", str(db), "--out-dir", str(out), "--table", "runs"]) == 0
    assert report.stat().st_gid == original.st_gid
    assert stat.S_IMODE(report.stat().st_mode) == 0o640
    assert os.getxattr(report, "user.trace-owner") == b"test"
    assert report.read_text() != "before\n"


@pytest.mark.skipif(not shutil.which("setfacl") or not shutil.which("getfacl"), reason="needs Linux ACL tools")
def test_export_preserves_a_linux_posix_acl(db, tmp_path):
    report = tmp_path / "runs.csv"
    report.write_text("before\n")
    setting = subprocess.run(["setfacl", "-m", "u:65534:r--", report], capture_output=True, text=True)
    if setting.returncode != 0:
        pytest.skip(f"filesystem does not support POSIX ACLs: {setting.stderr}")
    before = subprocess.check_output(["getfacl", "-c", report])
    assert export.main(["--db", str(db), "--out-dir", str(tmp_path), "--table", "runs"]) == 0
    assert subprocess.check_output(["getfacl", "-c", report]) == before
    assert report.read_text() != "before\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native macOS ACL and xattr APIs")
@pytest.mark.parametrize("with_acl", [False, True])
def test_repeat_export_preserves_macos_metadata(db, tmp_path, with_acl):
    report = tmp_path / "runs.csv"
    args = ["--db", str(db), "--out-dir", str(tmp_path), "--table", "runs"]
    assert export.main(args) == 0
    report.chmod(0o640)
    if with_acl:
        subprocess.run(["/bin/chmod", "+a", "everyone allow read", report], check=True)
    subprocess.run(["/usr/bin/xattr", "-w", "com.sregym.trace-test", "keep", report], check=True)
    acl_before = subprocess.check_output(["/bin/ls", "-le", report]).splitlines()[1:]
    before = report.stat()

    assert export.main([*args, "--problem", "no-match"]) == 0
    assert not list(csv.DictReader(io.StringIO(report.read_text())))
    assert stat.S_IMODE(report.stat().st_mode) == stat.S_IMODE(before.st_mode)
    assert (report.stat().st_uid, report.stat().st_gid) == (before.st_uid, before.st_gid)
    assert subprocess.check_output(["/bin/ls", "-le", report]).splitlines()[1:] == acl_before
    assert subprocess.check_output(["/usr/bin/xattr", "-p", "com.sregym.trace-test", report]).strip() == b"keep"


def test_darwin_copy_refuses_to_publish_if_native_copy_drops_an_attribute(monkeypatch):
    import ctypes

    libc = SimpleNamespace(
        fcopyfile=Mock(return_value=0),
        acl_get_fd_np=Mock(return_value=1),
        acl_init=Mock(),
        acl_set_fd_np=Mock(return_value=0),
        acl_free=Mock(),
    )
    monkeypatch.setattr(ctypes, "CDLL", lambda *_, **__: libc)
    monkeypatch.setattr(
        export, "_darwin_xattrs", lambda _libc, fd: {b"com.sregym.test": b"keep"} if fd == 1 else {}, raising=False
    )
    with pytest.raises(OSError, match="native copy did not preserve"):
        export._copy_darwin_attributes(1, 2)
    libc.acl_set_fd_np.assert_not_called()


def test_darwin_xattr_readback_compares_binary_and_empty_values():
    import ctypes

    attrs = {b"com.sregym.first": b"\x00\xffvalue", b"com.sregym.empty": b""}

    def read(value, buffer, size):
        if buffer is not None:
            assert size == len(value)
            ctypes.memmove(buffer, value, size)
        return len(value)

    libc = SimpleNamespace(
        flistxattr=Mock(side_effect=lambda _fd, buf, size, _: read(b"\0".join(attrs) + b"\0", buf, size)),
        fgetxattr=Mock(side_effect=lambda _fd, name, buf, size, _pos, _opts: read(attrs[name], buf, size)),
    )
    assert export._darwin_xattrs(libc, 1) == attrs


def test_cli_refuses_to_replace_a_readonly_report(db, tmp_path, capsys):
    old = tmp_path / "runs.csv"
    old.write_text("protected report\n")
    old.chmod(0o440)
    original = old.stat()
    with pytest.raises(SystemExit) as error:
        export.main(["--db", str(db), "--out-dir", str(tmp_path)])
    assert error.value.code == 2
    assert "not owned and writable" in capsys.readouterr().err
    assert old.read_text() == "protected report\n" and old.stat().st_ino == original.st_ino
    assert not (tmp_path / "steps.csv").exists()


@pytest.mark.parametrize("existing_first", [True, False], ids=["restore-old-file", "remove-new-file"])
@pytest.mark.skipif(
    sys.platform != "darwin" and not hasattr(os, "listxattr"),
    reason="requires access metadata support to replace old reports",
)
def test_cli_rolls_back_reports_when_publication_fails(db, tmp_path, monkeypatch, capsys, existing_first):
    out = tmp_path / "reports"
    out.mkdir()
    runs = out / "runs.csv"
    steps = out / "steps.csv"
    if existing_first:
        runs.write_text("previous runs\n")
    steps.write_text("previous steps\n")
    original = type(runs).replace

    def fail_publishing_steps(self, target):
        if target == steps:
            raise PermissionError("steps publication failed")
        return original(self, target)

    monkeypatch.setattr(type(runs), "replace", fail_publishing_steps)
    with pytest.raises(SystemExit) as error:
        export.main(["--db", str(db), "--out-dir", str(out)])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert "steps publication failed" in captured.err and not captured.out
    assert (runs.read_text() if runs.exists() else None) == ("previous runs\n" if existing_first else None)
    assert steps.read_text() == "previous steps\n"
    assert not (out / "tools.csv").exists()
    assert not list(out.glob(".trace-export-*"))


def test_cli_rolls_back_the_rename_interrupted_after_publication(db, tmp_path, monkeypatch):
    args = ["--db", str(db), "--out-dir", str(tmp_path)]
    assert export.main(args) == 0
    original = {table: (tmp_path / f"{table}.csv").read_bytes() for table in export.TABLES}
    replace = type(tmp_path).replace

    def interrupt_after_first_rename(self, target):
        replace(self, target)
        raise KeyboardInterrupt

    monkeypatch.setattr(type(tmp_path), "replace", interrupt_after_first_rename)
    with pytest.raises(KeyboardInterrupt):
        export.main([*args, "--problem", "no-match"])
    assert {table: (tmp_path / f"{table}.csv").read_bytes() for table in export.TABLES} == original


def test_cli_uses_the_same_snapshot_for_all_three_tables(db, tmp_path, monkeypatch):
    replacement = _doc(
        "traj-a",
        [Step(step_id=1, source="agent", actions=[Action(action_id="new", name="replacement-tool")])],
        problem="wrong_selector",
    )
    original = export._steps_for
    calls = 0

    def reingest_after_runs(conn, root_id, trajectory_id):
        nonlocal calls
        calls += 1
        if calls == 3:
            # The runs table read two trajectories. Change the DB as steps starts.
            store.upsert(replacement, db)
        return original(conn, root_id, trajectory_id)

    monkeypatch.setattr(export, "_steps_for", reingest_after_runs)
    assert export.main(["--db", str(db), "--out-dir", str(tmp_path)]) == 0
    assert "replacement-tool" not in (tmp_path / "tools.csv").read_text()
    steps = list(csv.DictReader(io.StringIO((tmp_path / "steps.csv").read_text())))
    assert sum(row["trajectory_id"] == "traj-a" for row in steps) == 3
    assert [r["name"] for r in _rows(db, "tools") if r["trajectory_id"] == "traj-a"] == ["replacement-tool"]


def test_cli_keeps_existing_reports_if_a_later_table_fails(db, tmp_path, monkeypatch, capsys):
    out_dir = tmp_path / "reports"
    out_dir.mkdir()
    old = {out_dir / f"{table}.csv": f"previous {table}\n" for table in export.TABLES}
    for path, contents in old.items():
        path.write_text(contents)
    original = export._steps_for
    calls = 0

    def fail_after_runs(conn, root_id, trajectory_id):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise sqlite3.OperationalError("steps read failed")
        return original(conn, root_id, trajectory_id)

    monkeypatch.setattr(export, "_steps_for", fail_after_runs)
    with pytest.raises(SystemExit) as error:
        export.main(["--db", str(db), "--out-dir", str(out_dir)])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert "steps read failed" in captured.err and not captured.out
    assert set(out_dir.iterdir()) == set(old)
    assert all(path.read_text() == contents for path, contents in old.items())


def test_cli_does_not_publish_if_a_destination_is_a_directory(db, tmp_path, capsys):
    out_dir = tmp_path / "reports"
    out_dir.mkdir()
    old = out_dir / "runs.csv"
    old.write_text("previous runs\n")
    (out_dir / "steps.csv").mkdir()

    with pytest.raises(SystemExit) as error:
        export.main(["--db", str(db), "--out-dir", str(out_dir)])
    assert error.value.code == 2
    assert "Output path is a directory" in capsys.readouterr().err
    assert old.read_text() == "previous runs\n"
    assert not (out_dir / "tools.csv").exists()


def test_cli_rejects_a_missing_database(tmp_path):
    with pytest.raises(SystemExit):
        export.main(["--db", str(tmp_path / "nope.db"), "--out-dir", str(tmp_path)])


@pytest.mark.parametrize("sql", ["", "CREATE TABLE unrelated (value TEXT)"], ids=["empty", "unrelated"])
def test_cli_refuses_non_trace_databases_without_touching_output(tmp_path, capsys, sql):
    db = tmp_path / "not-a-trace.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(sql)
    old_csv = tmp_path / "runs.csv"
    old_csv.write_text("previous report\n")
    for output in (["--out-dir", str(tmp_path)], ["--stdout", "--table", "runs"]):
        with pytest.raises(SystemExit) as error:
            export.main(["--db", str(db), *output])
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert "not an initialized SREGym trace database" in captured.err and not captured.out
    assert old_csv.read_text() == "previous report\n"
    assert not (tmp_path / "steps.csv").exists()


def test_cli_reads_the_requested_database_when_its_path_contains_uri_characters(tmp_path):
    db = tmp_path / "batch #5?local.db"
    store.upsert(_doc("trace", [Step(step_id=1, source="agent")]), db)
    assert export.main(["--db", str(db), "--out-dir", str(tmp_path)]) == 0
    (row,) = csv.DictReader(io.StringIO((tmp_path / "runs.csv").read_text()))
    assert row["trajectory_id"] == "trace"


def test_cli_refuses_to_replace_the_input_database(tmp_path, capsys):
    db = tmp_path / "runs.csv"
    store.upsert(_doc("trace", [Step(step_id=1, source="agent")]), db)
    before = db.read_bytes()

    with pytest.raises(SystemExit) as error:
        export.main(["--db", str(db), "--out-dir", str(tmp_path)])
    assert error.value.code == 2
    assert "Output path would replace the input database" in capsys.readouterr().err
    assert db.read_bytes() == before


@pytest.mark.parametrize("table", ["tool_calls", "trajectories"], ids=["v1", "early-v2"])
def test_cli_refuses_old_database_before_overwriting_exports(tmp_path, capsys, table):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    before = db.read_bytes()
    old_csv = tmp_path / "runs.csv"
    old_csv.write_text("previous export\n")
    for output in (["--out-dir", str(tmp_path)], ["--stdout", "--table", "runs"]):
        with pytest.raises(SystemExit) as exc:
            export.main(["--db", str(db), *output])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert "sregym.traces.store --db <new-db> ingest" in captured.err
        assert not captured.out
    assert old_csv.read_text() == "previous export\n"
    assert not (tmp_path / "steps.csv").exists()
    assert db.read_bytes() == before


def test_cli_exports_binary_json_from_the_real_store(tmp_path):
    image = ContentPart.model_validate({"type": "image", "source": {"media_type": "image/png", "path": "screen.png"}})
    arguments = {"cmd": "printf café"}
    steps = [
        Step(step_id=1, source="user", content=[ContentPart(type="text", text="look at café"), image]),
        Step(step_id=2, source="user", content=[image]),
        Step(
            step_id=3,
            source="agent",
            content=[ContentPart(type="text", text="checking"), ContentPart(type="action", action_id="c1")],
            actions=[Action(action_id="c1", name="shell", arguments=arguments)],
        ),
    ]
    db = tmp_path / "traces.db"
    store.upsert(_doc("binary-json", steps, agent="codex"), db)
    before = db.read_bytes()
    out = tmp_path / "export"

    assert export.main(["--db", str(db), "--out-dir", str(out)]) == 0

    with (out / "steps.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    with (out / "tools.csv").open(newline="") as handle:
        tools = list(csv.DictReader(handle))
    # Text parts are measured as text; a step with no text falls back to its content JSON.
    assert [int(row["text_chars"]) for row in rows] == [
        len("look at café"),
        len(json.dumps([image.model_dump(mode="json", exclude_none=True)])),
        len("checking"),
    ]
    assert int(tools[0]["arguments_chars"]) == len(json.dumps(arguments, ensure_ascii=False, separators=(",", ":")))
    assert (out / "runs.csv").exists()
    assert db.read_bytes() == before


@pytest.mark.parametrize(
    ("timestamps", "duration", "offsets"),
    [
        # v2 requires RFC 3339 times with a timezone, so a naive time can't reach the store.
        (["2026-09-08T10:00:00Z", "2026-09-08T10:00:30Z"], 30.0, [0.0, 30.0]),
        (["2026-09-08T10:00:00+02:00", "2026-09-08T08:00:30Z"], 30.0, [0.0, 30.0]),
        ([None, "2026-09-08T10:00:00Z", "2026-09-08T10:00:30Z"], 30.0, [None, 0.0, 30.0]),
        ([None, None], None, [None, None]),
    ],
)
def test_export_handles_timestamp_variants(tmp_path, timestamps, duration, offsets):
    steps = [
        Step(
            step_id=index,
            source="agent",
            start_time=timestamp,
            content=[ContentPart(type="text", text="checking")],
            actions=[Action(action_id=f"c{index}", name="shell", arguments={})],
        )
        for index, timestamp in enumerate(timestamps, start=1)
    ]
    db = tmp_path / "traces.db"
    store.upsert(_doc("timestamps", steps, agent="codex"), db)

    assert _rows(db, "runs")[0]["duration_s"] == duration
    assert [row["offset_s"] for row in _rows(db, "steps")] == offsets
    assert [row["offset_s"] for row in _rows(db, "tools")] == offsets
