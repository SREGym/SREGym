"""Shared glue for agents converted by the official ``atif`` SDK adapters."""

from __future__ import annotations

import io
import json
from typing import Any

import atif.adapters
from atif.adapters.protocol import ConvertOptions
from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps


def _root(doc: AtifTrajectoriesDocument) -> TrajectoryWithSteps:
    return next(entry for entry in doc.trajectories if entry.trajectory.parent_trajectory_id is None)


def load_events(
    events: list[dict[str, Any]],
    sdk_format: str,
    *,
    agent_name: str,
    trajectory_id: str | None,
    filename: str,
) -> AtifTrajectoriesDocument:
    """Convert native JSONL events with the SDK adapter named ``sdk_format``.

    The root agent is named ``agent_name`` (this package's agent names, e.g.
    ``claudecode``) rather than the SDK's format name (``claude-code``).
    """
    data = b"".join(json.dumps(event, ensure_ascii=False).encode() + b"\n" for event in events)
    options = ConvertOptions(trajectory_id=trajectory_id, filename=filename)
    doc = atif.adapters.load(io.BytesIO(data), from_format=sdk_format, options=options)
    root = _root(doc)
    agents = [root.trajectory.agent]
    if doc.meta.manifest is not None:
        agents += [p.trajectory.agent for p in doc.meta.manifest.trajectories if p.trajectory_id == root.trajectory_id]
    for agent in agents:
        if agent is not None:
            agent.name = agent_name
    return doc


def set_total_cost(doc: AtifTrajectoriesDocument, total_cost_usd: float) -> None:
    """Record a run's total cost on the root trajectory, its session and the manifest copies."""
    root = _root(doc)
    targets = [root.trajectory]
    targets += [record.session for record in doc.sessions if record.session_id == root.session_id]
    manifest = doc.meta.manifest
    if manifest is not None:
        targets += [p.trajectory for p in manifest.trajectories if p.trajectory_id == root.trajectory_id]
        targets += [p.session for p in manifest.sessions if p.session_id == root.session_id]
    for target in targets:
        if target.final_metrics is not None:
            target.final_metrics.total_cost_usd = total_cost_usd
