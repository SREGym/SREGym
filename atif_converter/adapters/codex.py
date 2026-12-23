"""Codex session JSONL to ATIF v2, using the official ``atif`` SDK adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from atif.v2.documents import AtifTrajectoriesDocument

from ._common import _load_jsonl, _sum_tokens
from ._sdk import load_events
from ._v2 import set_reported_totals

SDK_FORMAT = "codex"


def _reported_token_totals(events: list[dict[str, Any]]) -> dict[str, int | None] | None:
    """Read the latest usable cumulative snapshot, not the sum of visible steps."""
    for event in reversed(events):
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        usage = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(usage, dict):
            continue

        input_tokens = _sum_tokens(usage.get("input_tokens"))
        output_tokens = _sum_tokens(usage.get("output_tokens"))
        cached = _sum_tokens(usage.get("cached_input_tokens"))
        reasoning = _sum_tokens(usage.get("reasoning_output_tokens"))
        # The reported input and output already include cached and reasoning
        # tokens, respectively. Ignore an internally inconsistent snapshot.
        if input_tokens is not None and cached is not None and cached > input_tokens:
            continue
        if output_tokens is not None and reasoning is not None and reasoning > output_tokens:
            continue
        if any(value is not None for value in (input_tokens, output_tokens, cached, reasoning)):
            return {
                "total_input_tokens": input_tokens,
                "total_output_tokens": output_tokens,
                "total_cache_read_tokens": cached,
                "total_reasoning_tokens": reasoning,
            }
    return None


def convert_file(session_file: Path | str, *, trajectory_id: str | None = None) -> AtifTrajectoriesDocument | None:
    """Convert one Codex session JSONL file to ATIF v2, or ``None`` when it has no events."""
    session_file = Path(session_file)
    events = _load_jsonl(session_file)
    if not events:
        return None
    doc = load_events(events, SDK_FORMAT, agent_name="codex", trajectory_id=trajectory_id, filename=session_file.name)
    # A saved session can start after earlier calls, and the SDK can merge
    # multiple usage updates into one step. Keep its step metrics and use the
    # CLI's cumulative counters for the run totals.
    if (totals := _reported_token_totals(events)) is not None:
        set_reported_totals(doc, totals)
    return doc
