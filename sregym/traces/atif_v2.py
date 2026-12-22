"""
Read and write SREGym trajectories as ATIF v2 (``trajectory.atif.jsonl``).

v2 stores one JSON record per line. The agent adapters in ``atif_converter``
still build an ATIF v1 trajectory, which ``to_v2`` upgrades with the official
``atif`` SDK. ``load_v1`` projects v2 onto the SDK's v1 models for the trace store
and viewer. The original v2 file remains the source of truth.
"""

from pathlib import Path
from typing import Any, Literal

import atif
from atif.v1 import Trajectory
from atif.v2.documents import AtifTrajectoriesDocument

V2_FILENAME = "trajectory.atif.jsonl"
RunOutcome = Literal["completed", "failed"]


def to_v2(payload: dict[str, Any], *, outcome: RunOutcome | None = None) -> AtifTrajectoriesDocument:
    """Upgrade v1 to v2 and record the root outcome when it is known."""
    doc = atif.upgrade_v1(Trajectory.model_validate(payload))
    root = next(entry for entry in doc.trajectories if entry.trajectory.parent_trajectory_id is None)
    # The SDK infers "running" from missing stop reasons, even for a published run.
    root.trajectory.status = outcome
    return doc


def load_v1(path: Path) -> Trajectory:
    """
    Read a ``trajectory.atif.jsonl`` and return the SDK's v1 projection.

    Raises ``ValueError`` or ``atif.AtifError`` when the file is not a v2
    trajectory document holding exactly one top-level trajectory.
    """
    doc = atif.load(path)
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise ValueError("Only ATIF v2 trajectory documents are supported.")
    trajectories = atif.downgrade_to_v1(doc)
    if len(trajectories) != 1:
        raise ValueError(f"The file holds {len(trajectories)} top-level trajectories, expected one.")
    return trajectories[0]
