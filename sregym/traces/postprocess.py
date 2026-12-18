"""Host-side postprocess: convert raw run logs to ATIF ``trajectory.json``.

Walks a ``results/`` tree (or a single ``run_<n>`` directory), converts each run
to a validated ATIF trajectory, and writes ``<run_dir>/trajectory.json``.
Idempotent: re-running overwrites with byte-identical output.

Not every attempt reaches a ``run_<n>`` directory. When
``RunArtifacts.finalize_and_publish`` fails, the attempt's artifacts stay at
their staging path and the results CSV records it as
``artifact_staging_path``; a walk by directory name alone silently drops those
attempts. The tree walk reads that column so a staged attempt is converted in
place rather than lost.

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
import json
import logging
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from sregym.run_artifacts import STAGING_DIRNAME
from sregym.traces import convert
from sregym.traces.convert import RunPathInfo

logger = logging.getLogger(__name__)

_RUN_DIR_RE = re.compile(r"run_\d+")
OUTPUT_FILENAME = "trajectory.json"
# The results column the driver writes for an attempt whose artifacts never published.
STAGING_PATH_COLUMN = "artifact_staging_path"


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


def _batch_dir(path: Path) -> Path | None:
    """The campaign directory above ``path``: the one holding the staging root."""
    for parent in path.parents:
        if (parent / STAGING_DIRNAME).is_dir():
            return parent
    return None


def _staged_run(csv_path: Path, row: dict[str, str]) -> tuple[Path, RunPathInfo] | None:
    """Resolve one results-CSV row to its retained staging dir and canonical identity.

    The driver records ``artifact_staging_path`` relative to the working
    directory the campaign ran in, which need not be this process's. Only the
    ``<staging root>/<tool>/<artifact id>`` tail is taken from it and re-anchored
    on the campaign directory actually being walked, so the recovered path can
    never point outside the tree.
    """
    recorded = (row.get(STAGING_PATH_COLUMN) or "").strip()
    problem_id = (row.get("problem_id") or "").strip()
    attempt = (row.get("attempt") or "").strip()
    if not recorded or not problem_id or not attempt.isdigit():
        return None

    tail = Path(recorded).parts[-3:]
    batch_dir = _batch_dir(csv_path)
    if len(tail) != 3 or tail[0] != STAGING_DIRNAME or batch_dir is None:
        return None

    staged_dir = batch_dir.joinpath(*tail)
    if not staged_dir.is_dir():
        return None

    run, tool = int(attempt), tail[1]
    return staged_dir, RunPathInfo(
        batch=batch_dir.name,
        tool=tool,
        problem_id=problem_id,
        run=run,
        results_path=str(Path(batch_dir.name) / tool / problem_id / f"run_{run}"),
    )


def _iter_staged_runs(root: Path) -> Iterator[tuple[Path, RunPathInfo]]:
    """Yield the staging dir and identity of every attempt that never published."""
    if _is_run_dir(root):
        # One published run was asked for; the staging root sits outside it.
        return
    seen: set[Path] = set()
    for csv_path in sorted(root.rglob("*_results.csv")):
        try:
            with csv_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
        for row in rows:
            staged = _staged_run(csv_path, row)
            if staged is not None and staged[0] not in seen:
                seen.add(staged[0])
                yield staged


def write_trajectory(run_dir: Path, info: RunPathInfo | None = None) -> Path | None:
    """Convert one run dir and write ``trajectory.json``; return the path or None.

    ``info`` supplies the canonical identity for a staged run dir, whose own
    path carries none. Safe to call from the run pipeline: never raises on
    conversion/IO failure, and returns ``None`` for unknown tools or runs
    without a convertible session.
    """
    try:
        trajectory = convert.convert_run(run_dir, info)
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
    payload = trajectory.to_json_dict()
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    try:
        out_path.write_text(text, encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write %s: %s", out_path, exc)
        return None
    logger.debug("Wrote %s", out_path)
    return out_path


def postprocess(root: Path | str) -> list[Path]:
    """Convert every run under ``root`` (tree or single run dir).

    Covers both published ``run_<n>`` directories and the staging directories of
    attempts whose artifact finalization failed, which the results CSVs name.
    A staged trajectory is written beside the artifacts it was built from; it is
    not published into the results tree, because the staged artifacts have not
    passed finalization's checks.

    Returns the list of written ``trajectory.json`` paths.
    """
    root = Path(root)
    written: list[Path] = []
    for run_dir in _iter_run_dirs(root):
        out = write_trajectory(run_dir)
        if out is not None:
            written.append(out)
    for staged_dir, info in _iter_staged_runs(root):
        out = write_trajectory(staged_dir, info)
        if out is not None:
            logger.info("Recovered the trajectory of an unpublished attempt: %s", out)
            written.append(out)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sregym.traces.postprocess",
        description="Convert raw agent run logs into ATIF trajectory.json files.",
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
