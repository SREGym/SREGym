"""
Read and write SREGym trajectories as ATIF v2 (``trajectory.atif.jsonl``).

v2 stores one JSON record per line. SREGym's run metadata lives in the root
trajectory's ``org.sregym`` extension. The adapters in ``atif_converter`` build
v2 directly, and the trace store and viewer read it with ``load_v2``.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import atif
from atif.v2 import Trajectory
from atif.v2.documents import AtifTrajectoriesDocument
from atif.v2.records import AtifRecord

from atif_converter.adapters._v2 import root_entry as root_entry

V2_FILENAME = "trajectory.atif.jsonl"
# SREGym's own run metadata (problem, run, grade, stages) on the root trajectory.
SREGYM_EXTENSION = "org.sregym"
_V1_EXTENSION = "com.harborframework.v1"
RunOutcome = Literal["completed", "failed"]
# A single result can take up most of the viewer's existing 64 MiB file budget.
READ_LIMITS = atif.ReadLimits(max_line_bytes=64 * 1024 * 1024)


def sregym_meta(doc: AtifTrajectoriesDocument) -> dict[str, Any]:
    """SREGym's run metadata from the root trajectory, or an empty dict."""
    return trajectory_metadata(root_entry(doc).trajectory)


def trajectory_metadata(trajectory: Trajectory) -> dict[str, Any]:
    """Read native metadata or the legacy extra preserved by the SDK's v2 migration."""
    extensions = trajectory.extensions or {}
    if SREGYM_EXTENSION in extensions:
        metadata = extensions[SREGYM_EXTENSION]
    else:
        legacy = extensions.get(_V1_EXTENSION)
        extra = legacy.get("extra") if isinstance(legacy, dict) else None
        metadata = extra.get("sregym") if isinstance(extra, dict) else None
    return dict(metadata) if isinstance(metadata, dict) else {}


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


def write_v2(doc: AtifTrajectoriesDocument, path: Path) -> None:
    """Write atomically, within the size limits used by the readers."""
    document_limit = min(READ_LIMITS.max_document_bytes, READ_LIMITS.max_total_bytes)

    def checked_records() -> Iterator[AtifRecord]:
        total = 0
        for line, record in enumerate(doc.to_records(), 1):
            size = len(atif.dump_record(record))
            if size > READ_LIMITS.max_line_bytes:
                raise ValueError(f"ATIF record on line {line} exceeds the {READ_LIMITS.max_line_bytes}-byte limit")
            total += size + 1  # The SDK adds a newline after each record.
            if total > document_limit:
                raise ValueError(f"ATIF document exceeds the {document_limit}-byte limit")
            yield record

    atif.write_records(checked_records(), path, atomic=True)


def load_v2(path: Path) -> AtifTrajectoriesDocument:
    """
    Read and validate a ``trajectory.atif.jsonl`` with one root trajectory.

    Raises ``ValueError`` or ``atif.AtifError`` when the file is invalid, is not
    a v2 trajectory document, or does not hold exactly one root trajectory.
    """
    doc = atif.load(path, unknown="preserve", limits=READ_LIMITS)
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise ValueError("Only ATIF v2 trajectory documents are supported.")
    for finding in atif.validate_document(doc):
        if finding.severity == atif.Severity.ERROR:
            raise ValueError(f"Invalid ATIF v2 trajectory: {finding.rule_id}")
    root_entry(doc)  # raises ValueError unless there is exactly one root
    return doc
