"""Export ``traces.db`` to plain CSV/TSV for comparison across runs.

Three tables, because they answer different questions:

``runs``
    One row per benchmark attempt (root trajectory). Shows the identity,
    duration and totals of the attempt.

``steps``
    One row per recorded step, including subagent steps. Inherited Delta Mode
    context is not duplicated. ``offset_s`` and ``step_frac`` use each trajectory's
    first recorded step as the origin.

``tools``
    One row per action (a tool call and its output), for asking how two runs
    went about the same problem differently.

Column names follow ATIF v2 (``input_tokens``, ``output_tokens``,
``cache_read_tokens``, ...), the same names the store's tables use. Each export
reads one temporary SQLite snapshot, so new ingests do not change the output
or have to wait while CSV rows are written.

Existing reports are only replaced if their ownership and access metadata can
be preserved. Use a new output directory on filesystems that do not support this.
Exports to the same directory cannot publish concurrently. Each file is replaced
atomically; readers that need a matching set should wait for the export to finish.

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
import errno
import json
import logging
import os
import shutil
import sqlite3
import stat
import sys
import time
from collections.abc import Generator, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import quote

from sregym.traces.store import InvalidTraceDatabase, OldLayoutError, require_layout

logger = logging.getLogger("all.sregym.traces.export")

TABLES = ("runs", "steps", "tools")
_SNAPSHOT_STALL_SECONDS = 10


class ReportRollbackError(OSError):
    """Publication failed and at least one prior output could not be restored."""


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
    if row["trajectory_id"] != row["root_trajectory_id"]:
        # Encode each ID separately. Two separators also distinguish these keys
        # from every root key, which has at least three.
        root_id = quote(row["root_trajectory_id"], safe="")
        child_id = quote(row["trajectory_id"], safe="")
        return f"subagent/{root_id}/{child_id}"

    parts = [
        row["problem_id"] or "unknown-problem",
        row["agent_name"] or "unknown-agent",
        row["model_name"] or "unknown-model",
    ]
    if row["batch"]:
        parts.append(str(row["batch"]))
    if row["run"] is not None:
        parts.append(f"run{row['run']}")
    # A UUID prefix can be shared by many attempts started in quick succession.
    parts.append(quote(row["trajectory_id"], safe=""))
    return "/".join(parts)


def _connect(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _copy_snapshot(source: sqlite3.Connection, snapshot: sqlite3.Connection) -> None:
    best_remaining = None
    last_progress = time.monotonic()

    def progress(status: int, remaining: int, total: int) -> None:
        nonlocal best_remaining, last_progress
        now = time.monotonic()
        if status == sqlite3.SQLITE_OK and total and (best_remaining is None or remaining < best_remaining):
            best_remaining = remaining
            last_progress = now
        elif status != sqlite3.SQLITE_DONE and now - last_progress >= _SNAPSHOT_STALL_SECONDS:
            # Concurrent writes can repeatedly restart a backup. Don't wait forever.
            raise TimeoutError("Trace database snapshot stalled; retry after the active ingests finish.")

    source.backup(snapshot, pages=1024, progress=progress)


@contextmanager
def _snapshot(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    # The online backup is consistent even if an ingest commits during the copy.
    # Keep it on disk; a trace database can be larger than available memory.
    with (
        TemporaryDirectory(prefix="sregym-trace-export-") as scratch,
        closing(sqlite3.connect(Path(scratch) / "snapshot.db")) as snapshot,
    ):
        with closing(_connect(db_path)) as source:
            require_layout(source, db_path)
            _copy_snapshot(source, snapshot)
        snapshot.row_factory = sqlite3.Row
        require_layout(snapshot, db_path)
        yield snapshot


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
            "SELECT seq, name, action_id, errored, json(arguments) AS arguments_json "
            "FROM actions WHERE step_pk = ? ORDER BY seq",
            (step_pk,),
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

    with _snapshot(db_path) as conn:
        yield from _iter_rows(conn, table, **filters)


def _iter_rows(conn: sqlite3.Connection, table: str, **filters) -> Generator[dict, None, None]:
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
    with _snapshot(db_path) as conn:
        return _write_table(conn, table, handle, delimiter=delimiter, **filters)


def _write_table(conn: sqlite3.Connection, table: str, handle, *, delimiter: str, **filters) -> int:
    writer = csv.DictWriter(handle, fieldnames=list(columns_for(table)), delimiter=delimiter, extrasaction="raise")
    with closing(_iter_rows(conn, table, **filters)) as rows:
        first = next(rows, None)  # Catch query/setup errors before writing a header.
        writer.writeheader()
        if first is None:
            return 0
        writer.writerow(first)
        count = 1
        for row in rows:
            writer.writerow(row)
            count += 1
        return count


def _access_attributes(fd: int) -> dict[str, bytes]:
    return {name: os.getxattr(fd, name) for name in os.listxattr(fd)}


def _darwin_xattrs(libc, fd: int) -> dict[bytes, bytes]:
    import ctypes

    # Darwin's sys/xattr.h uses different signatures from Linux.
    libc.flistxattr.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    libc.flistxattr.restype = ctypes.c_ssize_t
    libc.fgetxattr.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    libc.fgetxattr.restype = ctypes.c_ssize_t

    def read_bytes(read) -> bytes:
        nonlocal remaining
        size = read(None, 0)
        if size == 0:
            return b""
        if size > remaining:
            raise OSError("Report extended attributes exceed the verification limit; use a new output path.")
        if size > 0:
            buffer = ctypes.create_string_buffer(size)
            actual = read(buffer, size)
            if actual > size:
                raise OSError("Report extended attributes changed while preparing the export.")
            if actual >= 0:
                remaining -= actual
                return buffer.raw[:actual]
        error = ctypes.get_errno()
        raise OSError(error, f"Cannot verify report extended attributes: {os.strerror(error)}")

    remaining = 16 * 1024 * 1024  # macOS resource forks can be arbitrarily large.
    names = read_bytes(lambda buffer, size: libc.flistxattr(fd, buffer, size, 0))
    return {
        name: read_bytes(lambda buffer, size, name=name: libc.fgetxattr(fd, name, buffer, size, 0, 0))
        for name in names.split(b"\0")
        if name
    }


def _copy_darwin_attributes(source: int, target: int) -> None:
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    # Darwin's copyfile.h. Copy only xattrs; leave the staged report data intact.
    copyfile_xattr = 1 << 2
    libc.fcopyfile.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    attrs = _darwin_xattrs(libc, source)
    if libc.fcopyfile(source, target, None, copyfile_xattr) != 0:
        error = ctypes.get_errno()
        raise OSError(error, f"Cannot copy existing report extended attributes: {os.strerror(error)}")
    # The system copier can skip individual attributes without reporting an error.
    if _darwin_xattrs(libc, target) != attrs:
        raise OSError("The native copy did not preserve existing report extended attributes.")

    # fcopyfile's ACL option merges inherited entries instead of copying the
    # exact access list. Read and set it directly through Darwin's sys/acl.h.
    acl_type_extended = 0x100
    libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.acl_get_fd_np.restype = ctypes.c_void_p
    libc.acl_init.argtypes = [ctypes.c_int]
    libc.acl_init.restype = ctypes.c_void_p
    libc.acl_set_fd_np.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    libc.acl_free.argtypes = [ctypes.c_void_p]
    acl = libc.acl_get_fd_np(source, acl_type_extended)
    if not acl and ctypes.get_errno() == errno.ENOENT:
        acl = libc.acl_init(0)  # Remove any ACL the staging directory supplied.
    if not acl:
        error = ctypes.get_errno()
        raise OSError(error, f"Cannot read existing report ACL: {os.strerror(error)}")
    try:
        if libc.acl_set_fd_np(target, acl, acl_type_extended) != 0:
            error = ctypes.get_errno()
            raise OSError(error, f"Cannot preserve existing report ACL: {os.strerror(error)}")
    finally:
        libc.acl_free(acl)


def _copy_report_attributes(source: int, target: int, path: Path) -> None:
    if sys.platform == "darwin":
        _copy_darwin_attributes(source, target)
        return
    if not hasattr(os, "listxattr"):
        raise OSError(f"Cannot verify existing report access metadata on this platform: {path}; use a new output path.")
    attrs = _access_attributes(source)
    inherited = _access_attributes(target)
    for name in inherited.keys() - attrs.keys():
        os.removexattr(target, name)
    for name, value in attrs.items():
        if inherited.get(name) != value:
            os.setxattr(target, name, value)
    if _access_attributes(target) != attrs:
        raise OSError(f"Cannot preserve existing report access metadata: {path}")


def _back_up_report(path: Path, staged: Path, backup: Path) -> Path | None:
    """Keep the previous inode and give the replacement the same access metadata."""
    try:
        previous = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(previous.st_mode):
        raise OSError(f"Existing report is not a regular file: {path}")
    if previous.st_uid != os.geteuid() or not previous.st_mode & 0o222:
        raise PermissionError(f"Existing report is not owned and writable by this user: {path}")
    source = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        current = os.fstat(source)
        if not os.path.samestat(previous, current):
            raise OSError(f"Existing report changed while preparing export: {path}")
        with staged.open("rb") as handle:
            target = handle.fileno()
            if os.fstat(target).st_gid != current.st_gid:
                os.fchown(target, -1, current.st_gid)
            os.fchmod(target, stat.S_IMODE(current.st_mode))
            _copy_report_attributes(source, target, path)
            replacement = os.fstat(target)
            if (replacement.st_uid, replacement.st_gid, stat.S_IMODE(replacement.st_mode)) != (
                current.st_uid,
                current.st_gid,
                stat.S_IMODE(current.st_mode),
            ):
                raise OSError(f"Cannot preserve existing report access metadata: {path}")
        os.link(path, backup, follow_symlinks=False)
        if not os.path.samestat(current, backup.lstat()):
            raise OSError(f"Existing report changed while preparing export: {path}")
    finally:
        os.close(source)
    return backup


def _publish_reports(completed: Sequence[tuple[Path, Path, Path | None]]) -> None:
    published = []
    try:
        for path, staged, backup in completed:
            try:
                previous = path.lstat()
            except FileNotFoundError:
                previous = None
            if (previous is None) != (backup is None) or (
                previous is not None and backup is not None and not os.path.samestat(previous, backup.lstat())
            ):
                raise OSError(f"Output path changed while preparing export: {path}")
            published_stat = staged.lstat()
            # Track the in-flight rename before it starts; a Ctrl-C can arrive
            # after the filesystem replaces the file but before Python returns.
            published.append((path, backup, published_stat))
            staged.replace(path)
    except BaseException as cause:
        errors = []
        for path, backup, published_stat in reversed(published):
            try:
                try:
                    current = path.lstat()
                except FileNotFoundError:
                    current = None
                if current is None and backup is None:
                    continue  # The pending rename did not create a file.
                if current is not None and backup is not None and os.path.samestat(current, backup.lstat()):
                    continue  # The pending rename did not replace the old inode.
                if current is None or not os.path.samestat(published_stat, current):
                    raise OSError(f"Output changed after publication: {path}")
                if backup is None:
                    path.unlink()
                else:
                    os.replace(backup, path)
            except OSError as exc:
                errors.append(str(exc))
        if errors:
            raise ReportRollbackError(f"{cause}; could not restore prior reports: {'; '.join(errors)}") from cause
        raise


def _write_files(
    conn: sqlite3.Connection, out_dir: Path, tables: Sequence[str], suffix: str, delimiter: str, **filters
) -> list[tuple[Path, int]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    completed = []
    # Stage all tables on the destination filesystem before publishing any of them.
    scratch = Path(mkdtemp(prefix=".trace-export-", dir=out_dir))
    keep_backups = False
    try:
        for table in tables:
            name = f"{table}.{suffix}"
            path = out_dir / name
            staged = scratch / name
            with staged.open("w", encoding="utf-8", newline="") as handle:
                count = _write_table(conn, table, handle, delimiter=delimiter, **filters)
            completed.append((path, staged, count))
        with _publication_lock(out_dir):
            ready = [
                (path, staged, _back_up_report(path, staged, scratch / f"{path.name}.previous"))
                for path, staged, _ in completed
            ]
            _publish_reports(ready)
    except ReportRollbackError as exc:
        keep_backups = True
        raise OSError(f"{exc}. Remaining backups are in {scratch}.") from exc
    finally:
        if not keep_backups:
            shutil.rmtree(scratch)
    return [(path, count) for path, _, count in completed]


@contextmanager
def _publication_lock(out_dir: Path) -> Iterator[None]:
    """Prevent another exporter from racing with publication or rollback."""
    import fcntl

    fd = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OSError(f"Another export is publishing reports in {out_dir}; try again.") from exc
        yield
    finally:
        os.close(fd)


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
    delimiter = "\t" if args.format == "tsv" else ","
    filters = {"problem": args.problem, "agent": args.agent, "model": args.model}
    tables = [args.table] if args.table else TABLES

    try:
        if not args.stdout:
            out_dir = Path(args.out_dir)
            source_db = Path(args.db).resolve()
            for table in tables:
                path = out_dir / f"{table}.{args.format}"
                if path.resolve() == source_db:
                    parser.error(f"Output path would replace the input database: {path}")
                if path.is_dir():
                    parser.error(f"Output path is a directory: {path}")
        with _snapshot(args.db) as conn:
            if args.stdout:
                _write_table(conn, args.table, sys.stdout, delimiter=delimiter, **filters)
                return 0
            completed = _write_files(conn, out_dir, tables, args.format, delimiter, **filters)
    except (OldLayoutError, InvalidTraceDatabase, sqlite3.Error, OSError) as exc:
        parser.error(str(exc))

    for path, n in completed:
        print(f"{path}: {n} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
