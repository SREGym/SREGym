"""
Claude Code session JSONL to ATIF v2, using the official ``atif`` SDK adapter.

SREGym can archive one session as several top-level JSONL fragments, so
:func:`convert_files` joins them (deduplicated by event ``uuid``, in timestamp
order) before the SDK converts them. Claude writes the run's authoritative
total cost to a separate stream output, so callers can pass it in.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from atif.v2.documents import AtifTrajectoriesDocument

from ._common import _load_jsonl
from ._sdk import load_events
from ._v2 import set_reported_totals

logger = logging.getLogger(__name__)

SDK_FORMAT = "claude-code"


def convert_files(
    session_files: list[Path],
    *,
    total_cost_usd: float | None = None,
    trajectory_id: str | None = None,
) -> AtifTrajectoriesDocument | None:
    """Convert one logical Claude Code session from one or more JSONL files."""
    session_files = [Path(path) for path in session_files]
    if not session_files:
        logger.debug("No Claude Code session files supplied")
        return None

    events: list[dict[str, Any]] = []
    seen_uuids: set[str] = set()
    for session_file in session_files:
        for event in _load_jsonl(session_file):
            uuid = event.get("uuid")
            if isinstance(uuid, str) and uuid:
                if uuid in seen_uuids:
                    continue
                seen_uuids.add(uuid)
            events.append(event)
    if not events:
        return None
    events.sort(key=lambda event: str(event.get("timestamp", "")))

    doc = load_events(
        events, SDK_FORMAT, agent_name="claudecode", trajectory_id=trajectory_id, filename=session_files[0].name
    )
    if total_cost_usd is not None:
        set_reported_totals(doc, {"total_cost_usd": total_cost_usd})
    return doc


def convert_file(session_file: Path | str, *, trajectory_id: str | None = None) -> AtifTrajectoriesDocument | None:
    """Convert one Claude Code session JSONL file to ATIF v2."""
    return convert_files([Path(session_file)], trajectory_id=trajectory_id)
