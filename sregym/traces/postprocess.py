"""
Host-side postprocess: convert raw run logs to ATIF v2 ``trajectory.atif.jsonl``.

Walks a ``results/`` tree (or a single ``run_<n>`` directory), converts each run
to a validated ATIF trajectory, and writes ``<run_dir>/trajectory.atif.jsonl``
(see ``atif_v2.py``).
Idempotent: re-running overwrites with byte-identical output.

Must run host-side, AFTER ``RunArtifacts.finalize_and_publish`` (which restores
the real ``problem_id`` into the canonical path). Conversion failures and
unconvertible runs are skipped, never fatal.

Usage::

    python -m sregym.traces.postprocess results/                          # whole tree
    python -m sregym.traces.postprocess results/<batch>/<tool>/<p>/run_1  # one run
"""

from __future__ import annotations

import argparse
import csv
import logging
import re
import sys
from pathlib import Path

import atif

from sregym.traces import atif_v2, convert

logger = logging.getLogger(__name__)

_RUN_DIR_RE = re.compile(r"run_\d+")
OUTPUT_FILENAME = atif_v2.V2_FILENAME
_AGENT_FAILURE_REASONS = {
    "agent_timeout",
    "agent_exited_before_all_stages_completed",
    "evaluation_timeout_after_agent_timeout",
    "evaluation_failed_after_agent_timeout",
}


def _is_run_dir(path: Path) -> bool:
    return path.is_dir() and bool(_RUN_DIR_RE.fullmatch(path.name))


def _iter_run_dirs(root: Path):
    """Yield run dirs under ``root`` (or ``root`` itself if it is a run dir)."""
    if _is_run_dir(root):
        yield root
        return
    for path in sorted(root.rglob("run_*")):
        if _is_run_dir(path):
            yield path


def _published_outcome(run_dir: Path) -> atif_v2.RunOutcome | None:
    """Read the runner's per-attempt result, without inferring an outcome from grades."""
    try:
        info = convert.parse_run_path(run_dir)
        path = run_dir / f"{info.problem_id}_results.csv"
        if path.is_symlink() or not path.is_file():
            return None
        with path.open(newline="", encoding="utf-8-sig") as stream:
            results = csv.DictReader(stream, strict=True)
            row = next(results, None)
            if row is None or next(results, None) is not None:
                return None
    except (OSError, ValueError, csv.Error):
        return None

    if row.get("problem_id") != info.problem_id or row.get("attempt") != str(info.run):
        return None

    if (row.get("timed_out") or "").lower() in {"true", "1"} or row.get("incomplete_reason") in _AGENT_FAILURE_REASONS:
        return "failed"
    if row.get("run_status") == "incomplete":
        try:
            if int(row.get("agent_return_code") or "0") != 0:
                return "failed"
        except ValueError:
            pass
    return "completed" if row.get("run_status") == "complete" else None


def write_trajectory(run_dir: Path) -> Path | None:
    """
    Convert one run dir and write ``trajectory.atif.jsonl``; return the path or None.

    Safe to call from the run pipeline: never raises on conversion/IO failure,
    and returns ``None`` for unknown tools or runs without a convertible session.
    """
    try:
        trajectory = convert.convert_run(run_dir)
    except ValueError as exc:
        logger.debug("Skipping %s: %s", run_dir, exc)
        return None
    except Exception as exc:  # defensive: never let one run abort the walk
        logger.warning("Failed to convert %s: %s", run_dir, exc)
        return None

    if trajectory is None:
        logger.warning("No convertible session in %s", run_dir)
        return None

    out_path = run_dir / OUTPUT_FILENAME
    try:
        doc = atif_v2.to_v2(trajectory.to_json_dict(), outcome=_published_outcome(run_dir))
        atif.dump(doc, out_path)
    except Exception as exc:  # defensive: an SDK or disk error must not break the run
        logger.warning("Could not write %s: %s", out_path, exc)
        return None
    logger.debug("Wrote %s", out_path)
    return out_path


def postprocess(root: Path | str) -> list[Path]:
    """
    Convert every run under ``root`` (tree or single run dir).

    Returns the list of written ``trajectory.atif.jsonl`` paths.
    """
    root = Path(root)
    written: list[Path] = []
    for run_dir in _iter_run_dirs(root):
        out = write_trajectory(run_dir)
        if out is not None:
            written.append(out)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sregym.traces.postprocess",
        description="Convert raw agent run logs into ATIF v2 trajectory.atif.jsonl files.",
    )
    parser.add_argument(
        "path",
        type=Path,
        help="A results/ tree root or a single run_<n> directory.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    if not args.path.exists():
        parser.error(f"path does not exist: {args.path}")

    written = postprocess(args.path)
    for out in written:
        print(out)
    logger.info("Wrote %d trajectory file(s).", len(written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
