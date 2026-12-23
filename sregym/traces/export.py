"""Export ``traces.db`` to plain CSV/TSV for comparison across runs.

Three tables, because they answer different questions:

``runs``
    One row per benchmark attempt (root trajectory). Shows the identity,
    duration and totals of the attempt.

``steps``
    One row per step, including subagent steps. Carries ``offset_s`` and ``step_frac``,
    measured from each trajectory's first step so trajectories of different
    lengths and start times can be compared.

``tools``
    One row per action (a tool call and its output), for asking how two runs
    went about the same problem differently.

Column names follow ATIF v2 (``input_tokens``, ``output_tokens``,
``cache_read_tokens``, ...), the same names the store's tables use.

Cumulative columns (``cum_cost_usd``, ``cum_input_tokens``, ...) are
precomputed rather than left to the plotting tool, because a running total is
the one transform every graphing front-end makes awkward and every comparison
of "where did the budget go" needs.

Usage::

    python -m sregym.traces.export --db results/traces.db --out-dir /tmp/export
    python -m sregym.traces.export --table steps --stdout | ...
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sqlite3
import sys
from collections.abc import Generator, Sequence
from contextlib import closing
from datetime import datetime
from pathlib import Path

from sregym.traces.store import OldLayoutError, check_layout

logger = logging.getLogger("all.sregym.traces.export")

TABLES = ("runs", "steps", "tools")

RUN_COLUMNS = (
    "run_key",
    "trajectory_id",
    "problem_id",
    "application",
    "agent_name",
    "agent_version",
    "model_name",
    "batch",
    "run",
    "status",
    "submitted",
    "diagnosis_submitted_step",
    "num_steps",
    "first_step_ts",
    "last_step_ts",
    "duration_s",
    "total_input_tokens",
    "total_output_tokens",
    "total_cache_read_tokens",
    "total_cache_write_tokens",
    "total_reasoning_tokens",
    "total_cost_usd",
    "action_count",
    "distinct_action_count",
    "ingested_at",
)

STEP_COLUMNS = (
    "run_key",
    "trajectory_id",
    "root_trajectory_id",
    "step_id",
    "ts",
    "offset_s",
    "step_frac",
    "source",
    "model_name",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "cost_usd",
    "cum_input_tokens",
    "cum_output_tokens",
    "cum_cost_usd",
    "action_count",
    "action_names",
    "text_chars",
)

TOOL_COLUMNS = (
    "run_key",
    "trajectory_id",
    "root_trajectory_id",
    "step_id",
    "offset_s",
    "seq",
    "name",
    "action_id",
    "errored",
    "arguments_chars",
)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        # ATIF accepts ISO-8601 timestamps with or without timezone information.
        return datetime.fromisoformat(value)
    except ValueError:
        logger.debug(f"Unparseable timestamp {value!r}")
        return None


def _elapsed_seconds(start: datetime | None, end: datetime | None) -> float | None:
    """Leave the interval unknown rather than guess a missing timezone."""
    if start is None or end is None:
        return None
    if (start.utcoffset() is None) != (end.utcoffset() is None):
        return None
    return (end - start).total_seconds()


def _run_key(row: sqlite3.Row) -> str:
    """A stable, human-sortable identifier for one run.

    Deliberately readable rather than a UUID: it becomes the series label in
    whatever plots this data, and `trajectory_id` is unreadable in a legend.
    """
    parts = [
        row["problem_id"] or "unknown-problem",
        row["agent_name"] or "unknown-agent",
        row["model_name"] or "unknown-model",
    ]
    if row["batch"]:
        parts.append(str(row["batch"]))
    if row["run"] is not None:
        parts.append(f"run{row['run']}")
    if row["trajectory_id"] == row["root_trajectory_id"]:
        # Disambiguate repeats of an otherwise identical key.
        parts.append(row["trajectory_id"][:8])
    else:
        # A subagent ID may appear in more than one run.
        parts.extend((row["root_trajectory_id"], row["trajectory_id"]))
    return "/".join(parts)


def _connect(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        check_layout(conn, db_path)
    except Exception:
        conn.close()
        raise
    return conn


def _select_trajectories(
    conn: sqlite3.Connection,
    *,
    include_subagents: bool,
    problem: str | None = None,
    agent: str | None = None,
    model: str | None = None,
) -> list[sqlite3.Row]:
    sql = (
        "SELECT t.* FROM trajectories AS t JOIN trajectories AS root "
        "ON root.root_trajectory_id = t.root_trajectory_id AND root.trajectory_id = t.root_trajectory_id"
    )
    clauses = [] if include_subagents else ["t.trajectory_id = t.root_trajectory_id"]
    params = []
    for column, value in (("problem_id", problem), ("agent_name", agent), ("model_name", model)):
        if value:
            clauses.append(f"root.{column} = ?")
            params.append(value)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += (
        " ORDER BY root.problem_id, root.agent_name, root.model_name, root.batch, root.run, t.root_trajectory_id, t.seq"
    )
    return list(conn.execute(sql, params))


def _steps_for(conn: sqlite3.Connection, root_trajectory_id: str, trajectory_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT *, json(content) AS content_json FROM steps "
            "WHERE root_trajectory_id = ? AND trajectory_id = ? ORDER BY seq",
            (root_trajectory_id, trajectory_id),
        )
    )


def _actions_for(conn: sqlite3.Connection, step_pk: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT *, json(arguments) AS arguments_json FROM actions WHERE step_pk = ? ORDER BY seq", (step_pk,)
        )
    )


def _text_chars(row: sqlite3.Row) -> int:
    """Length of the step's text parts, or of its whole content when it has no text (images, data)"""
    if row["text"]:
        return len(row["text"])
    if not row["content_json"]:
        return 0
    try:
        content = json.loads(row["content_json"])
    except (json.JSONDecodeError, TypeError):
        return len(str(row["content_json"]))
    # References to the step's own actions are counted in the tools table.
    other = [part for part in content if not (isinstance(part, dict) and part.get("type") == "action")]
    return len(json.dumps(other)) if other else 0


def iter_rows(
    db_path: Path | str,
    table: str,
    **filters,
) -> Generator[dict, None, None]:
    """Yield export rows for one table.

    Streams rather than materialising: a step-level export of a long campaign is
    large, and the caller usually just writes it straight out.
    """
    if table not in TABLES:
        raise ValueError(f"Unknown table {table!r}; expected one of {TABLES}")

    with closing(_connect(db_path)) as conn:
        for traj in _select_trajectories(conn, include_subagents=table != "runs", **filters):
            key = _run_key(traj)
            steps = _steps_for(conn, traj["root_trajectory_id"], traj["trajectory_id"])
            times = [_parse_ts(s["start_time"]) for s in steps]
            known = [t for t in times if t is not None]
            first, last = (known[0], known[-1]) if known else (None, None)
            duration = _elapsed_seconds(first, last)
            last_index = max(len(steps) - 1, 1)

            # Actions are needed for both the runs summary and the per-step rows.
            per_step_tools = {s["id"]: _actions_for(conn, s["id"]) for s in steps}

            if table == "runs":
                all_tools = [t for calls in per_step_tools.values() for t in calls]
                yield {
                    "run_key": key,
                    "trajectory_id": traj["trajectory_id"],
                    "problem_id": traj["problem_id"],
                    "application": traj["application"],
                    "agent_name": traj["agent_name"],
                    "agent_version": traj["agent_version"],
                    "model_name": traj["model_name"],
                    "batch": traj["batch"],
                    "run": traj["run"],
                    "status": traj["status"],
                    "submitted": traj["submitted"],
                    "diagnosis_submitted_step": traj["diagnosis_submitted_step"],
                    "num_steps": traj["num_steps"],
                    "first_step_ts": first.isoformat() if first else None,
                    "last_step_ts": last.isoformat() if last else None,
                    "duration_s": round(duration, 3) if duration is not None else None,
                    "total_input_tokens": traj["total_input_tokens"],
                    "total_output_tokens": traj["total_output_tokens"],
                    "total_cache_read_tokens": traj["total_cache_read_tokens"],
                    "total_cache_write_tokens": traj["total_cache_write_tokens"],
                    "total_reasoning_tokens": traj["total_reasoning_tokens"],
                    "total_cost_usd": traj["total_cost_usd"],
                    "action_count": len(all_tools),
                    "distinct_action_count": len({t["name"] for t in all_tools}),
                    "ingested_at": traj["ingested_at"],
                }
                continue

            cum_input = cum_output = 0
            cum_cost = 0.0
            for index, (step, ts) in enumerate(zip(steps, times, strict=True)):
                offset = _elapsed_seconds(first, ts)
                cum_input += step["input_tokens"] or 0
                cum_output += step["output_tokens"] or 0
                cum_cost += step["cost_usd"] or 0.0
                tools = per_step_tools[step["id"]]

                if table == "steps":
                    yield {
                        "run_key": key,
                        "trajectory_id": traj["trajectory_id"],
                        "root_trajectory_id": traj["root_trajectory_id"],
                        "step_id": step["step_id"],
                        "ts": step["start_time"],
                        "offset_s": round(offset, 3) if offset is not None else None,
                        "step_frac": round(index / last_index, 4),
                        "source": step["source"],
                        "model_name": step["model_name"],
                        "input_tokens": step["input_tokens"],
                        "output_tokens": step["output_tokens"],
                        "cache_read_tokens": step["cache_read_tokens"],
                        "cache_write_tokens": step["cache_write_tokens"],
                        "reasoning_tokens": step["reasoning_tokens"],
                        "cost_usd": step["cost_usd"],
                        "cum_input_tokens": cum_input,
                        "cum_output_tokens": cum_output,
                        "cum_cost_usd": round(cum_cost, 6),
                        "action_count": len(tools),
                        # Pipe-joined: commas would need quoting in CSV and this
                        # column is read by humans and split by scripts.
                        "action_names": "|".join(t["name"] or "" for t in tools),
                        "text_chars": _text_chars(step),
                    }
                else:  # tools
                    for tool in tools:
                        yield {
                            "run_key": key,
                            "trajectory_id": traj["trajectory_id"],
                            "root_trajectory_id": traj["root_trajectory_id"],
                            "step_id": step["step_id"],
                            "offset_s": round(offset, 3) if offset is not None else None,
                            "seq": tool["seq"],
                            "name": tool["name"],
                            "action_id": tool["action_id"],
                            "errored": tool["errored"],
                            "arguments_chars": len(tool["arguments_json"] or ""),
                        }


def columns_for(table: str) -> Sequence[str]:
    return {"runs": RUN_COLUMNS, "steps": STEP_COLUMNS, "tools": TOOL_COLUMNS}[table]


def write_table(db_path: Path | str, table: str, handle, *, delimiter: str = ",", **filters) -> int:
    """Write one table to an open text handle. Returns the row count."""
    writer = csv.DictWriter(handle, fieldnames=list(columns_for(table)), delimiter=delimiter, extrasaction="raise")
    writer.writeheader()
    count = 0
    for row in iter_rows(db_path, table, **filters):
        writer.writerow(row)
        count += 1
    return count


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export traces.db to CSV/TSV for cross-run comparison.",
    )
    parser.add_argument("--db", default="results/traces.db", help="Path to traces.db (default: results/traces.db)")
    parser.add_argument("--out-dir", default=None, help="Directory to write <table>.csv files into")
    parser.add_argument("--stdout", action="store_true", help="Write a single table to stdout instead of files")
    parser.add_argument(
        "--table",
        choices=TABLES,
        default=None,
        help="Table to export (required with --stdout; default: all three)",
    )
    parser.add_argument("--format", choices=("csv", "tsv"), default="csv")
    parser.add_argument("--problem", default=None, help="Only runs for this problem_id")
    parser.add_argument("--agent", default=None, help="Only runs for this agent_name")
    parser.add_argument("--model", default=None, help="Only runs for this model_name")
    args = parser.parse_args(argv)

    if not Path(args.db).exists():
        parser.error(f"No such database: {args.db}")
    if args.stdout and args.table is None:
        parser.error("--stdout needs --table (one table per stream)")
    if not args.stdout and args.out_dir is None:
        parser.error("Pass --out-dir, or --stdout with --table")
    try:
        # Check before creating files or writing a CSV header to stdout.
        with closing(_connect(args.db)):
            pass
    except OldLayoutError as exc:
        parser.error(str(exc))

    delimiter = "\t" if args.format == "tsv" else ","
    filters = {"problem": args.problem, "agent": args.agent, "model": args.model}

    if args.stdout:
        write_table(args.db, args.table, sys.stdout, delimiter=delimiter, **filters)
        return 0

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = "tsv" if args.format == "tsv" else "csv"
    for table in [args.table] if args.table else TABLES:
        path = out_dir / f"{table}.{suffix}"
        with open(path, "w", encoding="utf-8", newline="") as handle:
            n = write_table(args.db, table, handle, delimiter=delimiter, **filters)
        print(f"{path}: {n} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
