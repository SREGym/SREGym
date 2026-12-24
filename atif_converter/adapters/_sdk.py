"""Shared glue for agents converted by the official ``atif`` SDK adapters."""

from __future__ import annotations

import io
import json
from typing import Any

import atif.adapters
from atif.adapters.protocol import ConvertOptions
from atif.v2 import AtifTrajectoriesDocument

from ._v2 import UNNAMED_TOOL, keep_tokens_inclusive, root_entry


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
    # The SDK adapters can pass through a tool call with no name, or token parts
    # larger than their whole (cache over input, reasoning over output).
    for entry in doc.trajectories:
        for step in entry.steps:
            for action in step.actions:
                if not action.name:
                    action.name = UNNAMED_TOOL
    return keep_tokens_inclusive(doc)
