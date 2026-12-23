"""Shared helpers for adapters that build ATIF v2 documents themselves."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import atif
from atif.v2 import (
    AgentMetadata,
    AtifTrajectoriesDocument,
    DocumentMeta,
    FinalMetrics,
    Session,
    SessionRecord,
    Step,
    Trajectory,
    TrajectoryWithSteps,
)

SCHEMA_VERSION = "ATIF-v2.0"


def root_entry(doc: AtifTrajectoriesDocument) -> TrajectoryWithSteps:
    """Find the single document root, which can reference a parent in another file."""
    ids = {entry.trajectory_id for entry in doc.trajectories}
    roots = [entry for entry in doc.trajectories if entry.trajectory.parent_trajectory_id not in ids]
    if len(roots) != 1:
        raise ValueError(f"The document has {len(roots)} roots, expected one.")
    return roots[0]


def timestamp(value: Any) -> str | None:
    """RFC 3339 UTC time ("...Z") for an ISO 8601 string, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    elif parsed.utcoffset() == timedelta(0) and value.strip().endswith("Z"):
        return value.strip()  # already RFC 3339 UTC: keep its precision as written
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def unique_id(candidate: str, used: set[str]) -> str:
    """``candidate``, suffixed if needed: v2 action ids must be unique in a trajectory."""
    result, n = candidate, 1
    while result in used:
        result, n = f"{candidate}_{n}", n + 1
    used.add(result)
    return result


def set_reported_totals(doc: AtifTrajectoriesDocument, totals: dict[str, Any]) -> None:
    """Update run totals without changing steps or leaving manifest copies stale."""
    root = root_entry(doc)
    root_steps = len(root.steps)
    session_steps = sum(len(entry.steps) for entry in doc.trajectories if entry.session_id == root.session_id)

    def updated(metrics: FinalMetrics | None, total_steps: int) -> FinalMetrics:
        return (metrics or FinalMetrics(total_steps=total_steps)).model_copy(update=totals)

    root.trajectory.final_metrics = updated(root.trajectory.final_metrics, root_steps)
    for record in doc.sessions:
        if record.session_id == root.session_id:
            record.session.final_metrics = updated(record.session.final_metrics, session_steps)
    if (manifest := doc.meta.manifest) is not None:
        for record in manifest.sessions:
            if record.session_id == root.session_id:
                record.session.final_metrics = updated(record.session.final_metrics, session_steps)
        for record in manifest.trajectories:
            # The lightweight trajectory preview can omit final metrics.
            if record.trajectory_id == root.trajectory_id and record.trajectory.final_metrics is not None:
                record.trajectory.final_metrics = updated(record.trajectory.final_metrics, root_steps)


def build_document(
    steps: list[Step],
    *,
    agent: AgentMetadata,
    trajectory_id: str,
    session_id: str | None = None,
    extensions: dict[str, dict[str, Any]] | None = None,
    totals: dict[str, Any] | None = None,
) -> AtifTrajectoriesDocument:
    """
    Wrap one root trajectory's steps in a hydrated ATIF v2 document.

    Hydration fills what is derived from the steps: step counts, final metrics
    (on the trajectory and its session), status and the ``meta.manifest`` preview.
    ``totals`` sets final-metrics fields the steps can't give (e.g. usage reported
    apart from any step); it is applied to every copy of the totals.
    """
    entry = TrajectoryWithSteps(
        session_id=session_id,
        trajectory_id=trajectory_id,
        trajectory=Trajectory(agent=agent, extensions=extensions or None),
        steps=steps,
    )
    sessions = [SessionRecord(session_id=session_id, session=Session())] if session_id else []
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version=SCHEMA_VERSION, document_type="trajectories"),
        sessions=sessions,
        trajectories=[entry],
    )
    doc = atif.hydrate(doc)
    root = doc.trajectories[0].trajectory
    # Hydration leaves final metrics out when no step reports tokens. Keep the
    # step count anyway, as the v1 adapters did.
    if root.final_metrics is None:
        root.final_metrics = FinalMetrics(total_steps=len(steps))
    if totals:
        set_reported_totals(doc, totals)
    return doc
