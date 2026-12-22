"""
Write an ATIF v2 copy of a run's trajectory next to ``trajectory.json``.

v2 stores one JSON record per line (``trajectory.atif.jsonl``). Harbor writes v1
and v2 side by side until 2027-03-31, and so do we. ``trajectory.json`` (v1)
stays what the trace store and the viewer read.
"""

import logging
from pathlib import Path

import atif
import atif.v1

logger = logging.getLogger(__name__)

V2_FILENAME = "trajectory.atif.jsonl"


def to_v2(payload: dict):
    """
    Upgrade a v1 trajectory dict to an ATIF v2 document.

    We only convert after a run has ended, so a trajectory the upgrade leaves
    as ``running`` (or without a status) is marked ``completed``.
    """
    doc = atif.upgrade_v1(atif.v1.Trajectory.model_validate(payload))
    for entry in doc.trajectories:
        if entry.trajectory.status in (None, "running"):
            entry.trajectory.status = "completed"
    return doc


def write_v2(payload: dict, run_dir: Path) -> Path | None:
    """
    Write ``trajectory.atif.jsonl`` and return its path, or None on any failure.

    Never raises: the v2 file is an extra copy, so a problem here must not cost
    the run its ``trajectory.json``.
    """
    out_path = run_dir / V2_FILENAME
    try:
        atif.dump(to_v2(payload), out_path)
    except Exception as exc:
        logger.warning("Could not write %s: %s", out_path, exc)
        return None
    logger.debug("Wrote %s", out_path)
    return out_path
