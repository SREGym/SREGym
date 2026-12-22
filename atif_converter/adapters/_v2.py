"""Shared helpers for adapters that build ATIF v2 documents themselves"""

from __future__ import annotations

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


def build_document(
    steps: list[Step],
    *,
    agent: AgentMetadata,
    trajectory_id: str,
    session_id: str | None = None,
    extensions: dict[str, dict[str, Any]] | None = None,
) -> AtifTrajectoriesDocument:
    """
    Wrap one root trajectory's steps in a hydrated ATIF v2 document.

    Hydration fills what is derived from the steps: step counts, final metrics
    (on the trajectory and its session), status and the ``meta.manifest`` preview.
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
    # Hydration leaves final metrics out when no step reports tokens. Keep the
    # step count anyway, as the v1 adapters did.
    root = doc.trajectories[0].trajectory
    if root.final_metrics is None:
        root.final_metrics = FinalMetrics(total_steps=len(steps))
    return doc
