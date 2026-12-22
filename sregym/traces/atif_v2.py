"""
Read and write SREGym trajectories as ATIF v2 (``trajectory.atif.jsonl``).

v2 stores one JSON record per line. The agent adapters in ``atif_converter``
still build an ATIF v1 trajectory, which ``to_v2`` upgrades with the official
``atif`` SDK. ``load_v1`` goes the other way for code that still works on the v1
models (the trace store and the viewer), until the adapters produce v2 directly.
"""

from pathlib import Path
from typing import Any

import atif
import atif.v1
from atif.v2.documents import AtifTrajectoriesDocument

V2_FILENAME = "trajectory.atif.jsonl"


def to_v2(payload: dict[str, Any]) -> AtifTrajectoriesDocument:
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


def load_v1(path: Path) -> dict[str, Any]:
    """
    Read a ``trajectory.atif.jsonl`` and return its trajectory as a v1 dict.

    Raises ``ValueError`` or ``atif.AtifError`` when the file is not a v2
    trajectory document holding exactly one top-level trajectory.
    """
    doc = atif.load(path)
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise ValueError("Only ATIF v2 trajectory documents are supported.")
    trajectories = atif.downgrade_to_v1(doc)
    if len(trajectories) != 1:
        raise ValueError(f"The file holds {len(trajectories)} top-level trajectories, expected one.")
    return trajectories[0].model_dump(mode="json", exclude_none=True)
