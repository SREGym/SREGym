"""Shared glue for agents converted by the official ``atif`` SDK adapters."""

from __future__ import annotations

import io
import json
from typing import Any

import atif.adapters
from atif.adapters.protocol import ConvertOptions
from atif.v2 import AtifTrajectoriesDocument, FinalMetrics

from ._v2 import root_entry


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
    root = root_entry(doc)
    agents = [root.trajectory.agent]
    if doc.meta.manifest is not None:
        agents += [p.trajectory.agent for p in doc.meta.manifest.trajectories if p.trajectory_id == root.trajectory_id]
    for agent in agents:
        if agent is not None:
            agent.name = agent_name
    return doc


def set_total_cost(doc: AtifTrajectoriesDocument, total_cost_usd: float) -> None:
    """Record a run's total cost on the root trajectory, its session and the manifest copies."""
    root = root_entry(doc)
    if root.trajectory.final_metrics is None:
        root.trajectory.final_metrics = FinalMetrics(total_steps=len(root.steps))
    root.trajectory.final_metrics.total_cost_usd = total_cost_usd

    sessions = [record.session for record in doc.sessions if record.session_id == root.session_id]
    manifest = doc.meta.manifest
    if manifest is not None:
        sessions += [p.session for p in manifest.sessions if p.session_id == root.session_id]
        # The lightweight trajectory preview can omit final metrics.
        for preview in manifest.trajectories:
            if preview.trajectory_id == root.trajectory_id and preview.trajectory.final_metrics is not None:
                preview.trajectory.final_metrics.total_cost_usd = total_cost_usd
    session_steps = sum(len(entry.steps) for entry in doc.trajectories if entry.session_id == root.session_id)
    for session in sessions:
        if session.final_metrics is None:
            session.final_metrics = FinalMetrics(total_steps=session_steps)
        session.final_metrics.total_cost_usd = total_cost_usd
