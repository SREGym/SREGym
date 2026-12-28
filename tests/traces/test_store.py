"""Tests for the SQLite ATIF v2 trajectory store."""

import json
import shutil
import sqlite3
from pathlib import Path

import atif
import pytest
from atif.v2 import (
    Action,
    AgentMetadata,
    ContentPart,
    ReasoningContent,
    Step,
    StepMetrics,
    Trajectory,
    TrajectoryWithSteps,
)

from atif_converter.adapters._v2 import build_document
from sregym.traces import atif_v2, postprocess, store

FIXTURES = Path(__file__).parent / "fixtures"
PROBLEM = "service_port_conflict_hotel_reservation"
# Run-directory name (the agent the suite launched) -> fixture folder.
RUN_FIXTURES = {
    "claudecode": "claudecode_run",
    "codex": "codex_run",
    "copilot": "copilot_run_real",
    "gemini": "gemini_run",
    "opencode": "opencode_run",
    "stratus": "stratus_run",
    "cloudthinker_rca": "cloudthinker_run",
    "mini-sre": "mini_sre_run",
    "holmesgpt": "holmesgpt_run",
}


def _json(doc):
    return doc.model_dump(mode="json", exclude_none=True)


def _sample(trajectory_id="t1", *, problem_id=PROBLEM, agent="codex", submitted=True):
    """A small v2 document with text, reasoning, an action with output, metrics and SREGym metadata."""
    steps = [
        Step(step_id=1, source="user", content=[ContentPart(type="text", text="diagnose the issue")]),
        Step(
            step_id=2,
            source="agent",
            content=[
                ContentPart(type="reasoning", reasoning=ReasoningContent(text="let me look at the pods")),
                ContentPart(type="text", text="checking"),
                ContentPart(type="action", action_id="c1"),
            ],
            actions=[
                Action(
                    action_id="c1",
                    name="run_shell",
                    arguments={"cmd": "kubectl get pods"},
                    output=[ContentPart(type="text", text="pod/foo Running")],
                    extensions={"org.sregym.codex": {"exit_code": 0}},
                )
            ],
            metrics=StepMetrics(
                input_tokens=100, output_tokens=20, cache_read_tokens=50, reasoning_tokens=5, cost_usd=0.5
            ),
            extensions={"org.sregym.codex": {"note": "step-extra"}},
        ),
    ]
    meta = {
        "problem_id": problem_id,
        "run": 1,
        "results_path": f"0629_1125/{agent}/{problem_id}/run_1",
        "application": "Hotel Reservation",
        "submitted": submitted,
        "diagnosis_submitted_step": 2,
    }
    doc = build_document(
        steps,
        agent=AgentMetadata(name=agent, version="1.0"),
        trajectory_id=trajectory_id,
        extensions={atif_v2.SREGYM_EXTENSION: meta},
    )
    atif_v2.set_outcome(doc, "completed")
    return doc


def _with_subagent(trajectory_id="root", *, child_id=None):
    doc = _sample(trajectory_id)
    root = atif_v2.root_entry(doc)
    child = TrajectoryWithSteps(
        session_id=root.session_id,
        trajectory_id=child_id or f"{trajectory_id}/sub-1",
        trajectory=Trajectory(parent_trajectory_id=trajectory_id, agent=AgentMetadata(name="sub")),
        steps=[
            Step(step_id=1, source="agent", content=[ContentPart(type="text", text=f"sub work for {trajectory_id}")])
        ],
    )
    doc.trajectories.append(child)
    return doc


@pytest.mark.parametrize("agent", sorted(RUN_FIXTURES))
def test_every_agent_round_trips(tmp_path, agent):
    """The rebuilt document equals the file, so the tables and rest columns drop nothing."""
    run_dir = tmp_path / "results" / "0629_1125" / agent / PROBLEM / "run_1"
    run_dir.parent.mkdir(parents=True)
    shutil.copytree(FIXTURES / RUN_FIXTURES[agent], run_dir)
    path = postprocess.write_trajectory(run_dir)
    db = tmp_path / "traces.db"

    stored = store.ingest_trajectory_file(path, db)

    assert stored == f"0629_1125/{agent}/{PROBLEM}/run_1"
    assert _json(store.get(stored, db)) == _json(atif_v2.load_v2(path))


def test_sample_round_trips(tmp_path):
    db = tmp_path / "traces.db"
    doc = _sample()
    assert store.upsert(doc, db) == "t1"
    assert _json(store.get("t1", db)) == _json(doc)


def test_store_reads_a_record_at_the_input_byte_limit(tmp_path, monkeypatch):
    path = tmp_path / atif_v2.V2_FILENAME
    db = tmp_path / "traces.db"
    doc = _sample("at-limit")
    step = atif_v2.root_entry(doc).steps[-1]
    step.content.append(ContentPart(type="text", text="x" * 4096))
    step.metrics.cost_usd = 1e-7  # SDK and standard-library JSON spell this differently.
    max_line = max(len(atif.dump_record(record)) for record in doc.to_records())
    monkeypatch.setattr(atif_v2, "READ_LIMITS", atif.ReadLimits(max_line_bytes=max_line))

    atif_v2.write_v2(doc, path)
    assert store.ingest_trajectory_file(path, db) == "at-limit"
    assert atif.dumps(store.get("at-limit", db)) == atif.dumps(atif_v2.load_v2(path))


def test_round_trip_preserves_native_wire_envelopes(tmp_path):
    doc = build_document(
        [Step(step_id=1, source="agent")],
        agent=AgentMetadata(name="test"),
        trajectory_id="root",
        session_id="session",
    )
    rows = [json.loads(line) for line in atif.dumps(doc).splitlines()]
    rows[0]["meta"]["schema_version"] = "ATIF-v2.1"
    for record in rows:
        if record["type"] in {"meta", "trajectory", "step"}:
            record["future_field"] = record["type"]
        if record["type"] == "step":
            del record["session_id"]
    rows.insert(-1, {"type": "future-marker", "note": "before the step"})
    source = tmp_path / atif_v2.V2_FILENAME
    source.write_text("".join(json.dumps(record) + "\n" for record in rows))
    expected = atif_v2.load_v2(source)
    db = tmp_path / "traces.db"
    key = store.ingest_trajectory_file(source, db)
    assert atif.dumps(store.get(key, db)) == atif.dumps(expected)


def test_columns_hold_v2_values(tmp_path):
    db = tmp_path / "traces.db"
    store.upsert(_sample(), db)
    with store.connect(db) as conn:
        run = conn.execute(
            "SELECT status, agent_name, problem_id, application, batch, run, submitted, diagnosis_submitted_step, "
            "num_steps, total_input_tokens, total_cache_read_tokens, total_reasoning_tokens FROM trajectories"
        ).fetchone()
        step = conn.execute(
            "SELECT text, reasoning, input_tokens, cache_read_tokens, reasoning_tokens FROM steps WHERE step_id = 2"
        ).fetchone()
        action = conn.execute("SELECT action_id, name, output_text FROM actions").fetchone()
    assert tuple(run) == ("completed", "codex", PROBLEM, "Hotel Reservation", "0629_1125", 1, 1, 2, 2, 100, 50, 5)
    assert tuple(step) == ("checking", "let me look at the pods", 100, 50, 5)
    assert tuple(action) == ("c1", "run_shell", "pod/foo Running")


def test_sql_without_parsing(tmp_path):
    db = tmp_path / "traces.db"
    store.upsert(_sample(), db)
    with store.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM actions WHERE name = 'run_shell'").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM steps WHERE reasoning IS NOT NULL").fetchone()["n"] == 1
        assert conn.execute("SELECT arguments ->> '$.cmd' AS cmd FROM actions").fetchone()["cmd"] == "kubectl get pods"
        note = conn.execute("SELECT extensions ->> '$.\"org.sregym.codex\".note' AS note FROM steps WHERE step_id = 2")
        assert note.fetchone()["note"] == "step-extra"


def test_upsert_is_idempotent(tmp_path):
    db = tmp_path / "traces.db"
    store.upsert(_with_subagent(), db)
    store.upsert(_with_subagent(), db)  # clean replace, not duplicate
    with store.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM trajectories").fetchone()["n"] == 2
        assert conn.execute("SELECT COUNT(*) AS n FROM steps").fetchone()["n"] == 3
        assert conn.execute("SELECT COUNT(*) AS n FROM actions").fetchone()["n"] == 1


def test_subagent_rows_round_trip(tmp_path):
    db = tmp_path / "traces.db"
    doc = _with_subagent()
    store.upsert(doc, db)

    assert _json(store.get("root", db)) == _json(doc)
    # A subagent id returns the whole file it came from.
    assert _json(store.get("root/sub-1", db)) == _json(doc)
    assert {s.trajectory_id for s in store.query(db_path=db)} == {"root"}
    assert {s.trajectory_id for s in store.query(include_subagents=True, db_path=db)} == {"root", "root/sub-1"}
    assert store.stats(db)["total"] == 1


def test_subagent_ids_are_scoped_to_their_document(tmp_path):
    db = tmp_path / "traces.db"
    first = _with_subagent("run-a", child_id="worker")
    second = _with_subagent("run-b", child_id="worker")
    store.upsert(first, db)
    store.upsert(second, db)

    assert _json(store.get("run-a", db)) == _json(first)
    assert _json(store.get("run-b", db)) == _json(second)
    assert _json(store.get("worker", db, root_trajectory_id="run-b")) == _json(second)
    assert store.get("worker", db, root_trajectory_id="missing") is None
    with pytest.raises(ValueError, match="root_trajectory_id"):
        store.get("worker", db)

    store.upsert(_sample("run-a"), db)
    assert _json(store.get("run-b", db)) == _json(second)
    assert _json(store.get("worker", db)) == _json(second)


def test_document_root_cannot_replace_another_documents_subagent(tmp_path):
    db = tmp_path / "traces.db"
    first = _with_subagent("run-a", child_id="worker")
    second = _sample("worker")
    store.upsert(first, db)
    store.upsert(second, db)
    store.upsert(second, db)

    assert _json(store.get("run-a", db)) == _json(first)
    assert _json(store.get("worker", db)) == _json(second)
    assert _json(store.get("worker", db, root_trajectory_id="run-a")) == _json(first)
    with store.connect(db) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_root_with_a_parent_in_another_file_is_still_a_root(tmp_path):
    db = tmp_path / "traces.db"
    doc = _sample("child-run")
    atif_v2.root_entry(doc).trajectory.parent_trajectory_id = "some/other/file"
    store.upsert(doc, db)
    assert [s.trajectory_id for s in store.query(db_path=db)] == ["child-run"]
    assert _json(store.get("child-run", db)) == _json(doc)


def test_steps_without_actions_keep_their_shape(tmp_path):
    db = tmp_path / "traces.db"
    doc = _sample()
    root = atif_v2.root_entry(doc)
    root.steps[0].actions = None
    root.steps.append(Step(step_id=3, source="agent", content=[ContentPart(type="text", text="done")], actions=[]))
    store.upsert(doc, db)
    assert _json(store.get("t1", db)) == _json(doc)


def test_query_filters(tmp_path):
    db = tmp_path / "traces.db"
    store.upsert(_sample("a", problem_id="p1", agent="codex", submitted=True), db)
    store.upsert(_sample("b", problem_id="p1", agent="stratus", submitted=False), db)
    store.upsert(_sample("c", problem_id="p2", agent="codex", submitted=True), db)
    assert {s.trajectory_id for s in store.query(problem_id="p1", db_path=db)} == {"a", "b"}
    assert {s.trajectory_id for s in store.query(agent="codex", db_path=db)} == {"a", "c"}
    assert {s.trajectory_id for s in store.query(submitted=False, db_path=db)} == {"b"}


def test_stats_groups(tmp_path):
    db = tmp_path / "traces.db"
    store.upsert(_sample("a", problem_id="p1", agent="codex"), db)
    store.upsert(_sample("b", problem_id="p1", agent="stratus"), db)
    store.upsert(_sample("c", problem_id="p2", agent="codex"), db)
    assert store.stats(db) == {"total": 3, "by_problem": {"p1": 2, "p2": 1}, "by_agent": {"codex": 2, "stratus": 1}}


def test_stats_empty_db(tmp_path):
    db = tmp_path / "traces.db"
    store.init_db(db)
    assert store.stats(db) == {"total": 0, "by_problem": {}, "by_agent": {}}


def test_get_missing_returns_none(tmp_path):
    db = tmp_path / "traces.db"
    store.init_db(db)
    assert store.get("nope", db) is None


def test_ingest_tree_walks_and_skips_bad(tmp_path):
    db = tmp_path / "traces.db"
    results = tmp_path / "results"
    good = results / "0629_1125" / "codex" / "p1" / "run_1"
    good.mkdir(parents=True)
    atif_v2.write_v2(_sample("g1", problem_id="p1"), good / atif_v2.V2_FILENAME)
    bad = results / "0629_1125" / "codex" / "p2" / "run_1"
    bad.mkdir(parents=True)
    (bad / atif_v2.V2_FILENAME).write_text("{not valid json", encoding="utf-8")

    assert store.ingest_tree(results, db) == ["g1"]
    assert store.stats(db)["total"] == 1


def test_file_import_rejects_same_root_from_another_source(tmp_path, caplog):
    results = tmp_path / "results"
    first = results / "run_1" / atif_v2.V2_FILENAME
    second = results / "run_2" / atif_v2.V2_FILENAME
    for path, problem in ((first, "before"), (second, "collision")):
        path.parent.mkdir(parents=True)
        atif_v2.write_v2(_sample("copilot-cli", problem_id=problem), path)
    db = tmp_path / "traces.db"
    assert store.ingest_tree(results, db) == ["copilot-cli"]
    assert "already belongs to" in caplog.text
    assert store.query(db_path=db)[0].problem_id == "before"
    assert store.main(["--db", str(db), "ingest", str(second)]) == 2

    atif_v2.write_v2(_sample("copilot-cli", problem_id="rerun"), first)
    assert store.ingest_trajectory_file(first, db) == "copilot-cli"
    assert store.query(db_path=db)[0].problem_id == "rerun"


def test_direct_upsert_preserves_file_source(tmp_path):
    db = tmp_path / "traces.db"
    path = tmp_path / atif_v2.V2_FILENAME
    atif_v2.write_v2(_sample("same-root", problem_id="original"), path)
    assert store.ingest_trajectory_file(path, db) == "same-root"

    store.upsert(_sample("same-root", problem_id="updated-in-memory"), db)
    assert store.query(db_path=db)[0].problem_id == "updated-in-memory"
    assert store.ingest_trajectory_file(path, db) == "same-root"
    assert store.query(db_path=db)[0].problem_id == "original"


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE application_data (value TEXT); INSERT INTO application_data VALUES ('keep me');",
        "PRAGMA user_version = 42;",
        "PRAGMA application_id = 9876;",
        "CREATE VIEW application_view AS SELECT 'keep me';",
    ],
    ids=["unrelated-table", "unrelated-version", "application-id", "unrelated-view"],
)
def test_store_commands_do_not_adopt_foreign_databases(tmp_path, capsys, sql):
    db = tmp_path / "other-app.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(sql)
    before = db.read_bytes()
    path = tmp_path / atif_v2.V2_FILENAME
    atif_v2.write_v2(_sample(), path)

    for command in (["list"], ["stats"], ["ingest", str(path)]):
        assert store.main(["--db", str(db), *command]) == 2
        assert "not an initialized SREGym trace database" in capsys.readouterr().err
        assert db.read_bytes() == before


def test_list_missing_database_does_not_create_it(tmp_path, capsys):
    db = tmp_path / "missing.db"
    assert store.main(["--db", str(db), "list"]) == 2
    assert "No such trace database" in capsys.readouterr().err
    assert not db.exists()


def test_queries_use_readonly_connections(tmp_path, monkeypatch):
    db = tmp_path / "traces #5?local.db"
    store.upsert(_sample("read-only"), db)
    connect = sqlite3.connect

    def require_readonly(database, **kwargs):
        assert kwargs.get("uri") and database.endswith("?mode=ro")
        return connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", require_readonly)
    assert store.get("read-only", db) is not None
    assert store.query(db_path=db)[0].trajectory_id == "read-only"
    assert store.stats(db)["total"] == 1


def test_old_v1_database_is_refused_not_wiped(tmp_path):
    db = tmp_path / "traces.db"
    with sqlite3.connect(db) as conn:
        # Every table in the layout previously created by main, not just tool_calls.
        for table in ("trajectories", "steps", "tool_calls", "observation_results"):
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO tool_calls DEFAULT VALUES")

    original = db.read_bytes()
    with pytest.raises(store.OldLayoutError, match="rebuild from the trajectory files"):
        store.init_db(db)
    assert db.read_bytes() == original
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0] == 1


def test_old_v2_database_is_refused_not_wiped(tmp_path):
    db = tmp_path / "traces.db"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version = 2")
        conn.execute("CREATE TABLE trajectories (trajectory_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO trajectories VALUES ('old-run')")

    with pytest.raises(store.OldLayoutError, match="rebuild from the trajectory files"):
        store.init_db(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT trajectory_id FROM trajectories").fetchone()[0] == "old-run"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2


def test_cli_ingest_list_stats(tmp_path, capsys):
    db = tmp_path / "traces.db"
    path = tmp_path / atif_v2.V2_FILENAME
    atif_v2.write_v2(_sample("cli"), path)
    assert store.main(["--db", str(db), "ingest", str(path)]) == 0
    assert store.main(["--db", str(db), "list"]) == 0
    assert store.main(["--db", str(db), "stats"]) == 0
    out = capsys.readouterr().out
    assert "cli" in out and "total: 1" in out
