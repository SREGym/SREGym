"""
OpenCode -> ATIF v2 adapter.

A clean port of Harbor's ``OpenCode._convert_events_to_trajectory`` into
standalone, pure functions with no dependency on ``harbor`` or
``BaseInstalledAgent``.

Reads the **session JSON** exported by ``opencode export`` (captured to
``sessions/YYYY/MM/DD/session-<id>.json``). The session JSON carries agent
metadata (model, version), the user turn, and authoritative aggregate token
counts. If no session was exported (``export_session()`` failed), the adapter
returns ``None`` — the client's export is the reliability point, same as
codex's session copy.

Tokens: ``input_tokens`` counts input plus cache reads and writes, and
``output_tokens`` counts output plus reasoning (as Harbor did); reasoning and
cache writes also have their own v2 fields. When the session reports its own
totals, the uncached input count is kept in the final metrics'
``org.sregym.opencode`` extension.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atif.v2 import (
    Action,
    AgentMetadata,
    AtifTrajectoriesDocument,
    ContentPart,
    ModelMetadata,
    ReasoningContent,
    Step,
    StepMetrics,
)

from ._common import _sum_tokens
from ._v2 import build_document, tool_name, unique_id

logger = logging.getLogger(__name__)

AGENT_NAME = "opencode"
# The uncached input count from the session totals.
OPENCODE_EXTENSION = "org.sregym.opencode"


# --------------------------------------------------------------------------- #
# Helpers (ported from Harbor's static methods)
# --------------------------------------------------------------------------- #
def _millis_to_iso(timestamp_ms: int | float | None) -> str | None:
    """Convert a millisecond Unix timestamp to an RFC 3339 UTC string."""
    if timestamp_ms is None or isinstance(timestamp_ms, bool) or not isinstance(timestamp_ms, int | float):
        return None
    try:
        return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).isoformat().replace("+00:00", "Z")
    except (OSError, ValueError, OverflowError):
        return None


def _metrics_from_finish(finish: dict[str, Any]) -> tuple[StepMetrics | None, dict[str, int | None]]:
    """Build per-step metrics + a raw-tokens dict from a step-finish part."""
    tokens = finish.get("tokens", {})
    cost = finish.get("cost", 0) or 0
    input_tok = tokens.get("input")
    output_tok = tokens.get("output")
    reasoning_tok = tokens.get("reasoning")
    cache = tokens.get("cache") or {}
    cache_read = cache.get("read")
    cache_write = cache.get("write")

    raw = {
        "input": input_tok,
        "output": output_tok,
        "reasoning": reasoning_tok,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "cost": cost,
    }

    metrics: StepMetrics | None = None
    if tokens or cost:
        metrics = StepMetrics(
            input_tokens=_sum_tokens(input_tok, cache_read, cache_write),
            output_tokens=_sum_tokens(output_tok, reasoning_tok),
            cache_read_tokens=_sum_tokens(cache_read),
            cache_write_tokens=_sum_tokens(cache_write),
            reasoning_tokens=_sum_tokens(reasoning_tok),
            cost_usd=float(cost) if cost else None,
        )
    return metrics, raw


def _build_step_from_parts(
    parts: list[dict[str, Any]],
    finish: dict[str, Any],
    step_id: int,
    timestamp: str | None,
    model_name: str | None,
    used_ids: set[str],
) -> tuple[Step, dict[str, int | None]]:
    """Build an agent Step from a list of OpenCode parts + a step-finish part."""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    actions: list[Action] = []

    for part in parts:
        ptype = part.get("type")
        if ptype == "text":
            text = part.get("text", "")
            if text:
                text_parts.append(text)
        elif ptype == "reasoning":
            reasoning = part.get("text", "")
            if reasoning:
                reasoning_parts.append(reasoning)
        elif ptype == "tool":
            state = part.get("state", {})
            tool_input = state.get("input", {})
            tool_output = state.get("output")
            call_id = part.get("callID", part.get("id", ""))
            if not isinstance(tool_input, dict):
                tool_input = {"value": tool_input} if tool_input else {}
            raw_id = call_id if isinstance(call_id, str) and call_id else f"{AGENT_NAME}_call_{step_id}_{len(actions)}"
            actions.append(
                Action(
                    action_id=unique_id(raw_id, used_ids),
                    name=tool_name(part.get("tool")),
                    arguments=tool_input,
                    output=[ContentPart(type="text", text=str(tool_output))] if tool_output is not None else [],
                    errored=True if state.get("status") == "error" else None,
                )
            )

    metrics, raw = _metrics_from_finish(finish)
    content: list[ContentPart] = []
    if reasoning_parts:
        content.append(ContentPart(type="reasoning", reasoning=ReasoningContent(text="\n\n".join(reasoning_parts))))
    if text_parts:
        content.append(ContentPart(type="text", text="\n".join(text_parts)))
    content += [ContentPart(type="action", action_id=a.action_id) for a in actions]
    step = Step(
        step_id=step_id,
        start_time=timestamp,
        source="agent",
        model=ModelMetadata(name=model_name) if model_name else None,
        content=content,
        actions=actions,
        metrics=metrics,
    )
    return step, raw


# --------------------------------------------------------------------------- #
# Session JSON converter (primary)
# --------------------------------------------------------------------------- #
def _convert_from_session(session_path: Path, trajectory_id: str | None) -> AtifTrajectoriesDocument | None:
    """Convert an ``opencode export`` session JSON into an ATIF v2 document."""
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Skipping unreadable OpenCode session %s: %s", session_path, exc)
        return None
    if not isinstance(data, dict) or "messages" not in data:
        return None

    info = data.get("info", {}) if isinstance(data.get("info"), dict) else {}
    session_id = info.get("id") or session_path.stem.removeprefix("session-")
    version = info.get("version") or "unknown"
    model_info = info.get("model", {}) if isinstance(info.get("model"), dict) else {}
    model_name = model_info.get("id") or model_info.get("modelID")
    model_name = model_name if isinstance(model_name, str) and model_name else None

    # Some exports include authoritative aggregates; others contain only
    # per-message step-finish records.
    info_tokens = info.get("tokens")
    if not isinstance(info_tokens, dict):
        info_tokens = {}
    agg_cost = info.get("cost", 0) or 0

    steps: list[Step] = []
    used_ids: set[str] = set()

    for message in data["messages"]:
        if not isinstance(message, dict):
            continue
        msg_info = message.get("info", {}) if isinstance(message.get("info"), dict) else {}
        role = msg_info.get("role")
        parts = message.get("parts", []) if isinstance(message.get("parts"), list) else []
        time_info = msg_info.get("time", {}) if isinstance(msg_info.get("time"), dict) else {}
        timestamp = _millis_to_iso(time_info.get("created"))
        step_id = len(steps) + 1

        if role == "user":
            texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"]
            user_text = "\n".join(t for t in texts if t)
            if user_text:
                steps.append(
                    Step(
                        step_id=step_id,
                        start_time=timestamp,
                        source="user",
                        content=[ContentPart(type="text", text=user_text)],
                    )
                )
            continue

        if role != "assistant":
            continue

        # One assistant message = one agent step. Collect non-step-finish
        # parts as content; the step-finish part carries the metrics.
        content_parts = [p for p in parts if isinstance(p, dict) and p.get("type") != "step-finish"]
        finish_part = next((p for p in parts if isinstance(p, dict) and p.get("type") == "step-finish"), {})
        step, _raw = _build_step_from_parts(content_parts, finish_part, step_id, timestamp, model_name, used_ids)
        steps.append(step)

    if not steps:
        return None

    # Totals are summed from the steps unless the session reports its own.
    totals: dict[str, Any] = {"total_cost_usd": float(agg_cost)} if agg_cost else {}
    session_metrics = _metrics_from_finish({"tokens": info_tokens})[0] if info_tokens else None
    if session_metrics is not None:
        totals.update(
            total_input_tokens=session_metrics.input_tokens,
            total_output_tokens=session_metrics.output_tokens,
            total_cache_read_tokens=session_metrics.cache_read_tokens,
            total_cache_write_tokens=session_metrics.cache_write_tokens,
            total_reasoning_tokens=session_metrics.reasoning_tokens,
        )
        uncached = _sum_tokens(info_tokens.get("input"))
        if uncached is not None:
            totals["extensions"] = {OPENCODE_EXTENSION: {"uncached_input_tokens": uncached}}

    return build_document(
        steps,
        agent=AgentMetadata(
            name=AGENT_NAME,
            version=version if isinstance(version, str) else "unknown",
            model=ModelMetadata(name=model_name) if model_name else None,
        ),
        trajectory_id=trajectory_id or str(session_id),
        session_id=str(session_id),
        totals=totals,
    )


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #
def convert_file(session_file: Path | str, *, trajectory_id: str | None = None) -> AtifTrajectoriesDocument | None:
    """Convert one exported OpenCode session JSON file to an ATIF v2 document."""
    return _convert_from_session(Path(session_file), trajectory_id)
