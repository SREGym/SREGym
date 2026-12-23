"""
SQLite store for ATIF v2 trajectories, indexed by problem type.

Once a run's raw logs are normalized into a ``trajectory.atif.jsonl`` (see
``sregym.traces.postprocess``), this module ingests those files into a single
SQLite database so callers can query by problem type / agent / application,
and drill into reasoning and tool calls **with SQL** instead of writing another
parser.

Design:

* Relational schema mirroring ATIF v2: a trajectory has many steps, a step has
  many actions (a tool call together with its output). The fields people query
  are typed columns; content, arguments, outputs and extensions are ``JSONB``
  columns (SQLite 3.45+ binary JSON).
* Other v2 payload fields go into per-row ``rest`` columns. The document row
  retains the original record envelopes and order. ``get()`` reconstructs ATIF
  records from those envelopes and the indexed payloads.
* Each file is a document. Its trajectory IDs are scoped to that document;
  a subagent ID from one file can also appear in another file.
* Idempotent: re-ingesting replaces only the document identified by its root ID
  (the canonical results path). Its old rows are removed via ``ON DELETE CASCADE``.

The DB is a derived, rebuildable index -- the ``trajectory.atif.jsonl`` files remain
the source of truth. Older database layouts are refused with a message to
delete the database and ingest again; they are never wiped silently.

Usage::

    python -m sregym.traces.store ingest results/            # walk tree, ingest
    python -m sregym.traces.store --db traces.db ingest results/
    python -m sregym.traces.store list --problem service_port_conflict_hotel_reservation
    python -m sregym.traces.store stats
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any

import atif
from atif.v2 import Action, AtifTrajectoriesDocument, Step, TrajectoryWithSteps
from pydantic import TypeAdapter

from sregym.traces import atif_v2

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path("traces.db")

# The pipeline (main.py) auto-ingests to ``results/traces.db``. The CLI defaults
# to the same file so ``list``/``stats`` see the auto-ingested data without a
# ``--db`` flag.
CLI_DEFAULT_DB_PATH = Path("results") / DEFAULT_DB_PATH

SCHEMA_VERSION = 4
_TRACE_TABLES = {"documents", "trajectories", "steps", "actions"}
_OLD_TRACE_TABLES = _TRACE_TABLES | {"tool_calls", "observation_results"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    root_trajectory_id       TEXT NOT NULL PRIMARY KEY,
    schema_version           TEXT NOT NULL,
    source_path              TEXT,
    document                 JSONB NOT NULL   -- ordered record envelopes, without step and trajectory payloads
);

CREATE TABLE IF NOT EXISTS trajectories (
    trajectory_id            TEXT NOT NULL,
    root_trajectory_id       TEXT NOT NULL REFERENCES documents(root_trajectory_id) ON DELETE CASCADE,
    parent_trajectory_id     TEXT,               -- can name a trajectory in another file
    seq                      INTEGER NOT NULL,   -- order in the file
    session_id               TEXT,
    status                   TEXT,
    agent_name               TEXT,
    agent_version            TEXT,
    model_name               TEXT,
    start_time               TEXT,
    end_time                 TEXT,
    notes                    TEXT,
    problem_id               TEXT,
    application              TEXT,
    batch                    TEXT,
    run                      INTEGER,
    results_path             TEXT,
    submitted                INTEGER,
    diagnosis_submitted_step INTEGER,
    num_steps                INTEGER NOT NULL,
    total_input_tokens       INTEGER,
    total_output_tokens      INTEGER,
    total_cache_read_tokens  INTEGER,
    total_cache_write_tokens INTEGER,
    total_reasoning_tokens   INTEGER,
    total_cost_usd           REAL,
    total_steps              INTEGER,
    extensions               JSONB,
    agent_extensions         JSONB,
    final_metrics_extensions JSONB,
    rest                     JSONB NOT NULL,
    ingested_at              TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (root_trajectory_id, trajectory_id)
);

CREATE TABLE IF NOT EXISTS steps (
    id                 INTEGER PRIMARY KEY,
    root_trajectory_id TEXT NOT NULL,
    trajectory_id      TEXT NOT NULL,
    seq                INTEGER NOT NULL,
    step_id            INTEGER NOT NULL,
    source             TEXT NOT NULL,
    start_time         TEXT,
    end_time           TEXT,
    model_name         TEXT,
    stop_reason        TEXT,
    text               TEXT,                     -- text parts joined, for search
    reasoning          TEXT,                     -- reasoning parts joined, for search
    content            JSONB,
    input_tokens       INTEGER,
    output_tokens      INTEGER,
    cache_read_tokens  INTEGER,
    cache_write_tokens INTEGER,
    reasoning_tokens   INTEGER,
    cost_usd           REAL,
    metrics_extensions JSONB,
    extensions         JSONB,
    rest               JSONB NOT NULL,
    FOREIGN KEY (root_trajectory_id, trajectory_id)
        REFERENCES trajectories(root_trajectory_id, trajectory_id) ON DELETE CASCADE,
    UNIQUE (root_trajectory_id, trajectory_id, step_id)
);

CREATE TABLE IF NOT EXISTS actions (
    id          INTEGER PRIMARY KEY,
    step_pk     INTEGER NOT NULL REFERENCES steps(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    action_id   TEXT NOT NULL,
    name        TEXT,
    type        TEXT,
    errored     INTEGER,
    arguments   JSONB,
    output_text TEXT,                            -- text output parts joined, for search
    output      JSONB,
    extensions  JSONB,
    rest        JSONB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_traj_id      ON trajectories(trajectory_id);
CREATE INDEX IF NOT EXISTS idx_traj_problem ON trajectories(problem_id);
CREATE INDEX IF NOT EXISTS idx_traj_agent   ON trajectories(agent_name);
CREATE INDEX IF NOT EXISTS idx_traj_app     ON trajectories(application);
CREATE INDEX IF NOT EXISTS idx_traj_parent  ON trajectories(parent_trajectory_id);
CREATE INDEX IF NOT EXISTS idx_steps_source ON steps(source);
CREATE INDEX IF NOT EXISTS idx_act_step     ON actions(step_pk);
CREATE INDEX IF NOT EXISTS idx_act_name     ON actions(name);
"""

# Typed columns and where each value sits in the model's JSON dump. Everything
# not listed stays in ``rest``; ``get()`` puts the listed values back.
_TRAJECTORY_PATHS = {
    "parent_trajectory_id": ("parent_trajectory_id",),
    "status": ("status",),
    "agent_name": ("agent", "name"),
    "agent_version": ("agent", "version"),
    "model_name": ("agent", "model", "name"),
    "start_time": ("start_time",),
    "end_time": ("end_time",),
    "notes": ("notes",),
    "total_input_tokens": ("final_metrics", "total_input_tokens"),
    "total_output_tokens": ("final_metrics", "total_output_tokens"),
    "total_cache_read_tokens": ("final_metrics", "total_cache_read_tokens"),
    "total_cache_write_tokens": ("final_metrics", "total_cache_write_tokens"),
    "total_reasoning_tokens": ("final_metrics", "total_reasoning_tokens"),
    "total_cost_usd": ("final_metrics", "total_cost_usd"),
    "total_steps": ("final_metrics", "total_steps"),
    "extensions": ("extensions",),
    "agent_extensions": ("agent", "extensions"),
    "final_metrics_extensions": ("final_metrics", "extensions"),
}
_STEP_PATHS = {
    "step_id": ("step_id",),
    "source": ("source",),
    "start_time": ("start_time",),
    "end_time": ("end_time",),
    "model_name": ("model", "name"),
    "stop_reason": ("stop_reason",),
    "content": ("content",),
    "input_tokens": ("metrics", "input_tokens"),
    "output_tokens": ("metrics", "output_tokens"),
    "cache_read_tokens": ("metrics", "cache_read_tokens"),
    "cache_write_tokens": ("metrics", "cache_write_tokens"),
    "reasoning_tokens": ("metrics", "reasoning_tokens"),
    "cost_usd": ("metrics", "cost_usd"),
    "metrics_extensions": ("metrics", "extensions"),
    "extensions": ("extensions",),
}
_ACTION_PATHS = {
    "action_id": ("action_id",),
    "name": ("name",),
    "type": ("type",),
    "errored": ("errored",),
    "arguments": ("arguments",),
    "output": ("output",),
    "extensions": ("extensions",),
}
# Columns stored as JSONB (bound through jsonb(?), read back through json(col)).
_JSON_COLUMNS = {
    "extensions",
    "agent_extensions",
    "final_metrics_extensions",
    "metrics_extensions",
    "content",
    "arguments",
    "output",
    "rest",
    "document",
}
_BOOL_COLUMNS = {"errored"}


class OldLayoutError(RuntimeError):
    """The database was built with an older layout and has to be rebuilt."""


class InvalidTraceDatabase(ValueError):
    """The database does not contain an SREGym trace store."""


class SourceConflictError(ValueError):
    """Two different input files assert the same root trajectory ID."""


@dataclass(frozen=True)
class TrajectorySummary:
    """Lightweight row view for listings (no full payload)."""

    trajectory_id: str
    root_trajectory_id: str
    agent: str | None
    problem_id: str | None
    application: str | None
    run: int | None
    submitted: bool | None
    num_steps: int
    total_cost_usd: float | None


def check_layout(conn: sqlite3.Connection, db_path: Path | str) -> bool:
    """Return whether the database is initialized; reject nonempty unknown layouts."""
    # Read the header and catalog in one snapshot even if a writer is initializing the file.
    rows = conn.execute("""
        SELECT user_version, application_id, type, name
        FROM pragma_user_version(), pragma_application_id()
        LEFT JOIN sqlite_schema ON name NOT GLOB 'sqlite_*'
    """).fetchall()
    version, application_id = rows[0][:2]
    tables = {row[3] for row in rows if row[2] == "table"}
    if application_id == 0 and version == SCHEMA_VERSION and tables >= _TRACE_TABLES:
        return True
    if application_id == 0 and version == 0 and rows[0][3] is None:
        return False
    if (
        application_id == 0
        and 0 <= version < SCHEMA_VERSION
        and tables & {"tool_calls", "trajectories", "documents"}
        and tables <= _OLD_TRACE_TABLES
    ):
        raise OldLayoutError(
            f"{db_path} uses an old trace database layout. Keep it as a backup. Run "
            "`python -m sregym.traces.store --db <new-db> ingest results/` to rebuild from the trajectory files."
        )
    raise InvalidTraceDatabase(f"{db_path} is not an initialized SREGym trace database.")


def require_layout(conn: sqlite3.Connection, db_path: Path | str) -> None:
    """Reject empty, obsolete, and unrelated databases when reading traces."""
    if not check_layout(conn, db_path):
        raise InvalidTraceDatabase(f"{db_path} is not an initialized SREGym trace database.")


@contextmanager
def _read_connection(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    path = Path(db_path)
    if not path.exists():
        raise InvalidTraceDatabase(f"No such trace database: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")  # Validate and read rows from the same snapshot.
        require_layout(conn, db_path)
        yield conn
    finally:
        conn.close()


@contextmanager
def connect(db_path: Path | str = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    """Open a connection with schema ensured, FKs on, rows as dicts."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        if not check_layout(conn, db_path):
            conn.execute("BEGIN IMMEDIATE")
            # Recheck while holding the write lock; another process may have initialized it.
            if not check_layout(conn, db_path):
                for statement in _SCHEMA.strip().rstrip(";").split(";"):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Create the database file and schema if absent (no-op if present)."""
    with connect(db_path):
        pass


# --- JSON helpers -----------------------------------------------------------
#
# Writes bind a json.dumps string wrapped by SQLite's jsonb() function; reads
# select json(col) and parse the text. Callers doing SQL drill-down use
# json_extract(col, '$.path') / col ->> '$.path' directly on the blob.

_JSON_VALUE = TypeAdapter(Any)


def _json_compatible(value: Any) -> Any:
    """Apply the SDK model's JSON mode to an individual stored value."""
    return _JSON_VALUE.dump_python(value, mode="json", exclude_none=True)


def _dump(value: Any) -> str | None:
    """JSON-encode a value for a ``jsonb(?)`` bind, or None to store SQL NULL."""
    if value is None:
        return None
    return json.dumps(_json_compatible(value), ensure_ascii=False)


def _load(value: Any) -> Any:
    """Decode a value read as ``json(col)`` text back into Python, or None."""
    if value is None:
        return None
    return json.loads(value)


def _model_json(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude_none=True)


def _take(data: dict[str, Any], path: tuple[str, ...]) -> Any:
    """Remove and return the value at ``path``, or None. Parent dicts stay, even when empty."""
    node: Any = data
    for key in path[:-1]:
        node = node.get(key) if isinstance(node, dict) else None
        if node is None:
            return None
    return node.pop(path[-1], None) if isinstance(node, dict) else None


def _put(data: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    """Set ``path`` to ``value``, creating parent dicts; a None value is left out."""
    if value is None:
        return
    node = data
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value


def _split(data: dict[str, Any], paths: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    """Move the values at ``paths`` out of ``data`` into column values."""
    return {column: _take(data, path) for column, path in paths.items()}


def _join(row: sqlite3.Row, paths: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    """Rebuild a model's JSON from its ``rest`` column plus its typed columns."""
    data = _load(row["rest"]) or {}
    for column, path in paths.items():
        value = row[column]
        if column in _JSON_COLUMNS:
            value = _load(value)
        elif column in _BOOL_COLUMNS and value is not None:
            value = bool(value)
        _put(data, path, value)
    return data


def _bind(column: str, value: Any) -> Any:
    if column in _JSON_COLUMNS:
        return _dump(value)
    if column in _BOOL_COLUMNS and value is not None:
        return int(bool(value))
    return value


def _insert(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> int:
    columns = list(values)
    marks = ", ".join("jsonb(?)" if c in _JSON_COLUMNS else "?" for c in columns)
    cursor = conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})",
        [_bind(c, values[c]) for c in columns],
    )
    return cursor.lastrowid or 0


def _select(table: str, columns: list[str]) -> str:
    cols = ", ".join(f"json({c}) AS {c}" if c in _JSON_COLUMNS else c for c in columns)
    return f"SELECT {cols} FROM {table}"


def _joined_text(parts: list[Any] | None, kind: str) -> str | None:
    """Join the text of the ``kind`` parts (``text`` or ``reasoning``), or None."""
    texts = []
    for part in parts or []:
        if getattr(part, "type", None) != kind:
            continue
        value = part.text if kind == "text" else getattr(part.reasoning, "text", None)
        if value:
            texts.append(value)
    return "\n\n".join(texts) if texts else None


def _batch_from_results_path(results_path: str | None) -> str | None:
    """First path segment of ``<batch>/<tool>/<problem>/run_<n>``."""
    if not results_path:
        return None
    parts = Path(results_path).parts
    return parts[0] if parts else None


# --- Write path -------------------------------------------------------------


def _insert_trajectory(
    conn: sqlite3.Connection,
    entry: TrajectoryWithSteps,
    *,
    root_id: str,
    seq: int,
) -> None:
    """Insert one trajectory with its steps and actions."""
    trajectory = _model_json(entry.trajectory)
    columns = _split(trajectory, _TRAJECTORY_PATHS)
    entry_rest = _model_json(entry)
    for key in ("trajectory", "steps", "session_id", "trajectory_id"):
        entry_rest.pop(key, None)

    sregym = _json_compatible(atif_v2.trajectory_metadata(entry.trajectory)) if entry.trajectory_id == root_id else {}
    submitted = sregym.get("submitted")
    _insert(
        conn,
        "trajectories",
        {
            "trajectory_id": entry.trajectory_id,
            "root_trajectory_id": root_id,
            "seq": seq,
            "session_id": entry.session_id,
            **columns,
            "problem_id": sregym.get("problem_id"),
            "application": sregym.get("application"),
            "batch": _batch_from_results_path(sregym.get("results_path")),
            "run": sregym.get("run"),
            "results_path": sregym.get("results_path"),
            "submitted": None if submitted is None else int(bool(submitted)),
            "diagnosis_submitted_step": sregym.get("diagnosis_submitted_step"),
            "num_steps": len(entry.steps),
            "rest": {"entry": entry_rest, "trajectory": trajectory},
        },
    )
    for step_seq, step in enumerate(entry.steps):
        _insert_step(conn, root_id, entry.trajectory_id, step_seq, step)


def _insert_step(conn: sqlite3.Connection, root_id: str, trajectory_id: str, seq: int, step: Step) -> None:
    data = _model_json(step)
    # Actions get their own rows. An empty list stays as a marker so "no actions"
    # and "actions: []" both rebuild exactly.
    if "actions" in data:
        data["actions"] = []
    columns = _split(data, _STEP_PATHS)
    step_pk = _insert(
        conn,
        "steps",
        {
            "root_trajectory_id": root_id,
            "trajectory_id": trajectory_id,
            "seq": seq,
            **columns,
            "text": _joined_text(step.content, "text"),
            "reasoning": _joined_text(step.content, "reasoning"),
            "rest": data,
        },
    )
    for action_seq, action in enumerate(step.actions or []):
        _insert_action(conn, step_pk, action_seq, action)


def _insert_action(conn: sqlite3.Connection, step_pk: int, seq: int, action: Action) -> None:
    data = _model_json(action)
    columns = _split(data, _ACTION_PATHS)
    _insert(
        conn,
        "actions",
        {
            "step_pk": step_pk,
            "seq": seq,
            **columns,
            "output_text": _joined_text(action.output, "text"),
            "rest": data,
        },
    )


def _record_envelopes(doc: AtifTrajectoriesDocument) -> list[dict[str, Any]]:
    """Preserve wire order and extras without duplicating indexed step or trajectory bodies."""
    envelopes = []
    for record in doc.to_records():
        if record.type == "trajectory":
            wire = record.model_dump(mode="json", exclude_none=True, exclude={"trajectory"})
        elif record.type == "step":
            wire = record.model_dump(mode="json", exclude_none=True, exclude={"step"})
            wire["step"] = record.step.step_id
        else:
            wire = _model_json(record)
        envelopes.append(wire)
    return envelopes


def upsert(
    doc: AtifTrajectoriesDocument, db_path: Path | str = DEFAULT_DB_PATH, *, source_path: Path | None = None
) -> str:
    """Replace a document by root ID; keep its source unless importing from the same path."""
    root = atif_v2.root_entry(doc)
    source = str(source_path.resolve()) if source_path is not None else None
    envelopes = _record_envelopes(doc)
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute(
            "SELECT source_path FROM documents WHERE root_trajectory_id = ?", (root.trajectory_id,)
        ).fetchone()
        if prior is not None:
            if source is None:
                source = prior["source_path"]
            elif prior["source_path"] != source:
                existing = prior["source_path"] or "a document without a file source"
                raise SourceConflictError(
                    f"Root trajectory ID {root.trajectory_id!r} already belongs to {existing}; "
                    "give the new input a distinct root ID or use a different trace database."
                )
        conn.execute("DELETE FROM documents WHERE root_trajectory_id = ?", (root.trajectory_id,))
        _insert(
            conn,
            "documents",
            {
                "root_trajectory_id": root.trajectory_id,
                "schema_version": doc.meta.schema_version,
                "source_path": source,
                "document": envelopes,
            },
        )
        for seq, entry in enumerate(doc.trajectories):
            _insert_trajectory(conn, entry, root_id=root.trajectory_id, seq=seq)
    return root.trajectory_id


def ingest_trajectory_file(path: Path | str, db_path: Path | str = DEFAULT_DB_PATH) -> str | None:
    """Load, validate, and store one ``trajectory.atif.jsonl``; return its root id or None."""
    path = Path(path)
    try:
        doc = atif_v2.load_v2(path)
    except (OSError, ValueError, atif.AtifError) as exc:
        logger.warning("Skipping %s: %s", path, exc)
        return None
    try:
        return upsert(doc, db_path, source_path=path)
    except SourceConflictError as exc:
        logger.warning("Skipping %s: %s", path, exc)
        return None


def ingest_tree(root: Path | str, db_path: Path | str = DEFAULT_DB_PATH) -> list[str]:
    """
    Ingest every ``trajectory.atif.jsonl`` under ``root`` (or a single file).

    Returns the list of stored root ``trajectory_id``s.
    """
    root = Path(root)
    files = [root] if root.is_file() else sorted(root.rglob(atif_v2.V2_FILENAME))
    stored: list[str] = []
    for f in files:
        tid = ingest_trajectory_file(f, db_path)
        if tid is not None:
            stored.append(tid)
    return stored


# --- Read path (rows -> v2 document) ----------------------------------------

_TRAJECTORY_COLUMNS = ["root_trajectory_id", "trajectory_id", "session_id", "rest", *_TRAJECTORY_PATHS]
_STEP_COLUMNS = ["id", "rest", *_STEP_PATHS]
_ACTION_COLUMNS = ["rest", *_ACTION_PATHS]


def _build_entry(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    rest = _load(row["rest"]) or {}
    trajectory = rest.get("trajectory") or {}
    for column, path in _TRAJECTORY_PATHS.items():
        value = _load(row[column]) if column in _JSON_COLUMNS else row[column]
        _put(trajectory, path, value)
    steps = []
    for step_row in conn.execute(
        _select("steps", _STEP_COLUMNS) + " WHERE root_trajectory_id = ? AND trajectory_id = ? ORDER BY seq",
        (row["root_trajectory_id"], row["trajectory_id"]),
    ):
        step = _join(step_row, _STEP_PATHS)
        actions = [
            _join(action_row, _ACTION_PATHS)
            for action_row in conn.execute(
                _select("actions", _ACTION_COLUMNS) + " WHERE step_pk = ? ORDER BY seq", (step_row["id"],)
            )
        ]
        if actions or "actions" in step:
            step["actions"] = actions
        steps.append(step)
    entry = dict(rest.get("entry") or {})
    entry.update({"session_id": row["session_id"], "trajectory_id": row["trajectory_id"], "trajectory": trajectory})
    entry["steps"] = steps
    return entry


def _restore_records(envelopes: list[dict[str, Any]], entries: dict[str, dict[str, Any]]) -> AtifTrajectoriesDocument:
    steps = {
        (trajectory_id, step["step_id"]): step for trajectory_id, entry in entries.items() for step in entry["steps"]
    }
    # Use the SDK reader to restore record metadata and order, without depending
    # on its private attributes or buffering a second large copy in memory.
    with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as wire:
        max_line_bytes = 1
        for envelope in envelopes:
            if envelope["type"] == "trajectory":
                envelope["trajectory"] = entries[envelope["trajectory_id"]]["trajectory"]
            elif envelope["type"] == "step":
                envelope["step"] = steps[(envelope["trajectory_id"], envelope["step"])]
            record = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            max_line_bytes = max(max_line_bytes, len(record))
            wire.write(record + b"\n")
        # The input was already checked. Re-encoding DB values can change the
        # byte length (for example 1e-7 -> 1e-07), even when the record is unchanged.
        size = max(wire.tell(), 1)
        wire.seek(0)
        doc = atif.load(
            wire,
            unknown="preserve",
            limits=atif.ReadLimits(max_line_bytes=max_line_bytes, max_document_bytes=size, max_total_bytes=size),
        )
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise ValueError("Expected an ATIF trajectories document.")
    return doc


def get(
    trajectory_id: str, db_path: Path | str = DEFAULT_DB_PATH, *, root_trajectory_id: str | None = None
) -> AtifTrajectoriesDocument | None:
    """Rebuild a document by its root ID or an unambiguous subagent ID.

    Pass ``root_trajectory_id`` to look up an ID within a specific document.
    An unqualified lookup prefers a root and raises if multiple subagents match.
    """
    with _read_connection(db_path) as conn:
        sql = "SELECT root_trajectory_id FROM trajectories WHERE trajectory_id = ?"
        if root_trajectory_id is not None:
            found = conn.execute(sql + " AND root_trajectory_id = ?", (trajectory_id, root_trajectory_id)).fetchall()
        else:
            found = conn.execute(
                sql + " ORDER BY (root_trajectory_id = trajectory_id) DESC LIMIT 2", (trajectory_id,)
            ).fetchall()
        if not found:
            return None
        root_id = found[0]["root_trajectory_id"]
        if len(found) > 1 and root_id != trajectory_id:
            raise ValueError(
                f"Trajectory ID {trajectory_id!r} appears in multiple documents; specify root_trajectory_id."
            )
        envelopes = _load(
            conn.execute(
                "SELECT json(document) AS document FROM documents WHERE root_trajectory_id = ?", (root_id,)
            ).fetchone()["document"]
        )
        rows = conn.execute(
            _select("trajectories", _TRAJECTORY_COLUMNS) + " WHERE root_trajectory_id = ? ORDER BY seq",
            (root_id,),
        ).fetchall()
        entries = {row["trajectory_id"]: _build_entry(conn, row) for row in rows}
    return _restore_records(envelopes, entries)


# --- Query / stats ----------------------------------------------------------


def query(
    *,
    problem_id: str | None = None,
    agent: str | None = None,
    application: str | None = None,
    submitted: bool | None = None,
    include_subagents: bool = False,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[TrajectorySummary]:
    """
    List trajectory summaries matching the filters (all optional).

    By default only each file's root trajectory is listed; set
    ``include_subagents`` to include subagent rows.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if not include_subagents:
        clauses.append("trajectory_id = root_trajectory_id")
    if problem_id is not None:
        clauses.append("problem_id = ?")
        params.append(problem_id)
    if agent is not None:
        clauses.append("agent_name = ?")
        params.append(agent)
    if application is not None:
        clauses.append("application = ?")
        params.append(application)
    if submitted is not None:
        clauses.append("submitted = ?")
        params.append(int(submitted))

    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT trajectory_id, root_trajectory_id, agent_name, problem_id, application, run, submitted, "
        "num_steps, total_cost_usd FROM trajectories" + where + " ORDER BY problem_id, agent_name, run"
    )
    with _read_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        TrajectorySummary(
            trajectory_id=r["trajectory_id"],
            root_trajectory_id=r["root_trajectory_id"],
            agent=r["agent_name"],
            problem_id=r["problem_id"],
            application=r["application"],
            run=r["run"],
            submitted=None if r["submitted"] is None else bool(r["submitted"]),
            num_steps=r["num_steps"],
            total_cost_usd=r["total_cost_usd"],
        )
        for r in rows
    ]


def stats(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Counts overall and grouped by problem type and agent (root trajectories)."""
    root = "WHERE trajectory_id = root_trajectory_id"
    with _read_connection(db_path) as conn:
        total = conn.execute(f"SELECT COUNT(*) AS n FROM trajectories {root}").fetchone()["n"]
        by_problem = {
            r["problem_id"]: r["n"]
            for r in conn.execute(
                f"SELECT problem_id, COUNT(*) AS n FROM trajectories {root} "
                "GROUP BY problem_id ORDER BY n DESC, problem_id"
            )
        }
        by_agent = {
            r["agent_name"]: r["n"]
            for r in conn.execute(
                f"SELECT agent_name, COUNT(*) AS n FROM trajectories {root} "
                "GROUP BY agent_name ORDER BY n DESC, agent_name"
            )
        }
    return {"total": total, "by_problem": by_problem, "by_agent": by_agent}


# --- CLI --------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m sregym.traces.store",
        description="Store and query ATIF v2 trajectories in SQLite.",
    )
    parser.add_argument("--db", type=Path, default=CLI_DEFAULT_DB_PATH, help="SQLite DB path.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ingest = sub.add_parser("ingest", help="Ingest trajectory.atif.jsonl files under a path.")
    p_ingest.add_argument("path", type=Path, help="A results/ tree or a single trajectory.atif.jsonl.")

    p_list = sub.add_parser("list", help="List stored trajectories.")
    p_list.add_argument("--problem", help="Filter by problem_id.")
    p_list.add_argument("--agent", help="Filter by agent name.")
    p_list.add_argument("--application", help="Filter by application display name.")
    p_list.add_argument("--submitted", choices=("true", "false"), help="Filter by submission success.")

    sub.add_parser("stats", help="Show counts by problem type and agent.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        return _run_command(args)
    except (OldLayoutError, InvalidTraceDatabase, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 2


def _run_command(args: argparse.Namespace) -> int:
    if args.command == "ingest":
        if not args.path.exists():
            print(f"path does not exist: {args.path}", file=sys.stderr)
            return 2
        stored = ingest_tree(args.path, args.db)
        for tid in stored:
            print(tid)
        logger.info("Ingested %d trajectory(ies) into %s.", len(stored), args.db)
        return 2 if not stored and args.path.is_file() else 0

    if args.command == "list":
        submitted = {"true": True, "false": False}.get(getattr(args, "submitted", None))
        summaries = query(
            problem_id=args.problem,
            agent=args.agent,
            application=args.application,
            submitted=submitted,
            db_path=args.db,
        )
        for s in summaries:
            cost = "" if s.total_cost_usd is None else f"${s.total_cost_usd:.4f}"
            print(
                f"{str(s.agent):<11} {str(s.problem_id):<40} run={s.run} "
                f"steps={s.num_steps:<4} submitted={s.submitted} {cost}\t{s.trajectory_id}"
            )
        logger.info("%d trajectory(ies).", len(summaries))
        return 0

    if args.command == "stats":
        s = stats(args.db)
        print(f"total: {s['total']}")
        print("by problem type:")
        for k, v in s["by_problem"].items():
            print(f"  {k}: {v}")
        print("by agent:")
        for k, v in s["by_agent"].items():
            print(f"  {k}: {v}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
