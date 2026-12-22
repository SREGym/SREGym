"""
Read and write SREGym trajectories as ATIF v2 (``trajectory.atif.jsonl``).

v2 stores one JSON record per line. SREGym's run metadata lives in the root
trajectory's ``org.sregym`` extension. Adapters that still build ATIF v1 are
upgraded with ``to_v2``, which uses the official ``atif`` SDK.

``load_v1`` projects v2 onto the SDK's v1 models for the trace store
and viewer. The original v2 file remains the source of truth.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import atif
from atif.v1 import Trajectory
from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps
from atif.v2.records import AtifRecord

V2_FILENAME = "trajectory.atif.jsonl"
# SREGym's own run metadata (problem, run, grade, stages) on the root trajectory.
SREGYM_EXTENSION = "org.sregym"
RunOutcome = Literal["completed", "failed"]
# A single result can take up most of the viewer's existing 64 MiB file budget.
_READ_LIMITS = atif.ReadLimits(max_line_bytes=64 * 1024 * 1024)


def root_entry(doc: AtifTrajectoriesDocument) -> TrajectoryWithSteps:
    """The top-level trajectory; subagent trajectories have a parent."""
    return next(entry for entry in doc.trajectories if entry.trajectory.parent_trajectory_id is None)


def sregym_meta(doc: AtifTrajectoriesDocument) -> dict[str, Any]:
    """SREGym's run metadata from the root trajectory, or an empty dict."""
    return dict((root_entry(doc).trajectory.extensions or {}).get(SREGYM_EXTENSION) or {})


def set_outcome(doc: AtifTrajectoriesDocument, outcome: RunOutcome | None) -> None:
    """Record the run's published outcome as the root status."""
    root = root_entry(doc)
    # The SDK infers "running" from missing stop reasons, even for a published run.
    root.trajectory.status = outcome
    if doc.meta.manifest is not None:
        # The SDK builds the manifest from separate copies of the body records.
        for preview in doc.meta.manifest.trajectories:
            if preview.trajectory_id == root.trajectory_id:
                preview.trajectory.status = outcome
                break


def to_v2(payload: dict[str, Any], *, outcome: RunOutcome | None = None) -> AtifTrajectoriesDocument:
    """Upgrade v1 to v2 and record the root outcome when it is known."""
    doc = atif.upgrade_v1(Trajectory.model_validate(payload))
    set_outcome(doc, outcome)
    return doc


def write_v2(doc: AtifTrajectoriesDocument, path: Path) -> None:
    """Write atomically, within the size limits used by the readers."""
    document_limit = min(_READ_LIMITS.max_document_bytes, _READ_LIMITS.max_total_bytes)

    def checked_records() -> Iterator[AtifRecord]:
        total = 0
        for line, record in enumerate(doc.to_records(), 1):
            size = len(atif.dump_record(record))
            if size > _READ_LIMITS.max_line_bytes:
                raise ValueError(f"ATIF record on line {line} exceeds the {_READ_LIMITS.max_line_bytes}-byte limit")
            total += size + 1  # The SDK adds a newline after each record.
            if total > document_limit:
                raise ValueError(f"ATIF document exceeds the {document_limit}-byte limit")
            yield record

    atif.write_records(checked_records(), path, atomic=True)


def load_v1(path: Path) -> Trajectory:
    """
    Read a ``trajectory.atif.jsonl`` and return the SDK's v1 projection.

    Raises ``ValueError`` or ``atif.AtifError`` when the file is invalid or
    does not hold exactly one top-level v2 trajectory.
    """
    doc = atif.load(path, limits=_READ_LIMITS)
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise ValueError("Only ATIF v2 trajectory documents are supported.")
    # Downgrading can repair invalid source records, such as duplicate step IDs.
    for finding in atif.validate_document(doc):
        if finding.severity == atif.Severity.ERROR:
            raise ValueError(f"Invalid ATIF v2 trajectory: {finding.rule_id}")
    trajectories = atif.downgrade_to_v1(doc)
    if len(trajectories) != 1:
        raise ValueError(f"The file holds {len(trajectories)} top-level trajectories, expected one.")
    trajectory = trajectories[0]
    # Downgrading drops extensions it does not know, so restore SREGym's metadata
    # where the v1 readers expect it.
    meta = sregym_meta(doc)
    if meta:
        trajectory.extra = {**(trajectory.extra or {}), "sregym": meta}
    return trajectory
