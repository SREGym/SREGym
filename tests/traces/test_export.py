"""The exporter exists to make runs comparable, so that is what these check.

The load-bearing columns are ``offset_s`` and ``step_frac``: without them two
runs sit on different parts of an absolute time axis and cannot be overlaid.
Everything else is bookkeeping.
"""

import csv
import io
import json
import sqlite3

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


def test_cli_rejects_a_missing_database(tmp_path):
    with pytest.raises(SystemExit):
        export.main(["--db", str(tmp_path / "nope.db"), "--out-dir", str(tmp_path)])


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
        assert "sregym.traces.store ingest" in captured.err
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
