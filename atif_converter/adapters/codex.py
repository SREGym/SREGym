"""Codex session JSONL to ATIF v2, using the official ``atif`` SDK adapter."""

from __future__ import annotations

from pathlib import Path

from atif.v2.documents import AtifTrajectoriesDocument

from ._common import _load_jsonl
from ._sdk import load_events

SDK_FORMAT = "codex"


def convert_file(session_file: Path | str, *, trajectory_id: str | None = None) -> AtifTrajectoriesDocument | None:
    """Convert one Codex session JSONL file to ATIF v2, or ``None`` when it has no events."""
    session_file = Path(session_file)
    events = _load_jsonl(session_file)
    if not events:
        return None
    return load_events(events, SDK_FORMAT, agent_name="codex", trajectory_id=trajectory_id, filename=session_file.name)
