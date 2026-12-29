"""
HolmesGPT -> ATIF v2 adapter.

Input: ``holmesgpt_transcript.jsonl``, written by ``clients/holmesgpt``. HolmesGPT has no session
file of its own, so the client records each model call as HolmesGPT makes it. NDJSON:

    {"type":"meta", "agent":"holmesgpt", "version":..., "model":..., "max_steps":...}
    {"type":"message", "stage":"diagnosis", "message":{"role":"system"|"user"|"tool", "content":...}}
    {"type":"model_call", "stage":"diagnosis", "call":1, "message":{"content":..., "tool_calls":[...]},
     "usage":{...}, "cost_usd":..., "finish_reason":..., "latency_s":...}
    {"type":"submit", "stage":"diagnosis", "by":"driver", "outcome":"answered"|"timeout"}

- One model call is one step. Its tool calls are the step's actions, and a later ``tool`` message
  with the same ``tool_call_id`` is the action's output.
- HolmesGPT never sees SREGym's API: the driver submits. The stage boundary therefore comes from
  the ``submit`` records, not from a tool output.
- Usage is already in SREGym's token metrics v2.
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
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

from ..errors import ConversionFailedError
from ._common import _load_jsonl, _stringify, _sum_tokens
from ._v2 import build_document, timestamp, tool_name, unique_id

AGENT_NAME = "holmesgpt"
TRANSCRIPT_NAME = "holmesgpt_transcript.jsonl"
HOLMESGPT_EXTENSION = "org.sregym.holmesgpt"


def _metrics(usage: Any, cost: float | None) -> StepMetrics | None:
    """Map a model call's token counts and estimated cost to standard ATIF metrics."""
    if not isinstance(usage, dict):
        usage = {}
    values = {
        "cost_usd": cost,
        "input_tokens": _sum_tokens(usage.get("input_tokens")),
        "output_tokens": _sum_tokens(usage.get("output_tokens")),
        "cache_read_tokens": _sum_tokens(usage.get("cached_input_tokens")),
        "cache_write_tokens": _sum_tokens(usage.get("cache_creation_input_tokens")),
        "reasoning_tokens": _sum_tokens(usage.get("reasoning_output_tokens")),
    }
    return StepMetrics(**values) if any(value is not None for value in values.values()) else None


def _arguments(value: Any) -> dict[str, Any]:
    """Tool arguments are a JSON string that the model may have written badly."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {"input": value}
    return value if isinstance(value, dict) else {"input": value}


def convert_records(
    records: list[dict[str, Any]],
    *,
    agent_version: str | None = None,
    trajectory_id: str | None = None,
    fallback_id: str = AGENT_NAME,
) -> AtifTrajectoriesDocument:
    """Build one ATIF v2 document from the transcript's records."""
    meta = next((record for record in records if record.get("type") == "meta"), {})
    model = meta.get("model") or None
    effort = meta.get("reasoning_effort") or None
    pending: dict[str, deque[Action]] = defaultdict(deque)

    steps: list[Step] = []
    stages: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for record in records:
        kind = record.get("type")
        message = record.get("message") or {}
        if kind == "message" and message.get("role") in ("system", "user"):
            text = _stringify(message.get("content"))
            steps.append(
                Step(
                    step_id=len(steps) + 1,
                    start_time=timestamp(record.get("ts")),
                    source=message["role"],
                    content=[ContentPart(type="text", text=text)] if text else [],
                )
            )
        elif kind == "message" and message.get("role") == "tool":
            if matches := pending.get(message.get("tool_call_id")):
                action = matches.popleft()
                action.output.append(ContentPart(type="text", text=_stringify(message.get("content"))))
        elif kind == "model_call":
            # Results follow the call that issued them. A later turn may
            # reuse the ID even when the first call never produced output.
            pending.clear()
            actions = []
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                action = Action(
                    action_id=unique_id(call.get("id") or f"call-{len(steps) + 1}", used_ids),
                    name=tool_name(function.get("name")),
                    arguments=_arguments(function.get("arguments")),
                    output=[],
                )
                actions.append(action)
                if call.get("id"):
                    pending[call["id"]].append(action)
            content = []
            if message.get("reasoning_content"):
                reasoning = ReasoningContent(text=_stringify(message["reasoning_content"]))
                content.append(ContentPart(type="reasoning", reasoning=reasoning))
            if message.get("content"):
                content.append(ContentPart(type="text", text=_stringify(message["content"])))
            content += [ContentPart(type="action", action_id=action.action_id) for action in actions]
            details = {
                key: record[key]
                for key in ("stage", "call", "finish_reason", "latency_s", "cost_usd", "error")
                if record.get(key) is not None
            }
            steps.append(
                Step(
                    step_id=len(steps) + 1,
                    start_time=timestamp(record.get("ts")),
                    source="agent",
                    model=ModelMetadata(name=model, reasoning_effort=effort) if model else None,
                    content=content,
                    actions=actions,
                    metrics=_metrics(record.get("usage"), record.get("cost_usd")),
                    extensions={HOLMESGPT_EXTENSION: details} if details else None,
                )
            )
        elif kind == "submit":
            pending.clear()
            stages.append({"stage": record.get("stage"), "outcome": record.get("outcome"), "last_step": len(steps)})

    if not any(step.source == "agent" for step in steps):
        raise ConversionFailedError("HolmesGPT transcript holds no model calls")

    root: dict[str, Any] = {"stages": stages}
    diagnosis = next((stage for stage in stages if stage["stage"] == "diagnosis"), None)
    if diagnosis and diagnosis["last_step"]:
        root["diagnosis_submitted_step"] = diagnosis["last_step"]
    settings = {key: meta[key] for key in ("max_steps", "diagnosis_share") if meta.get(key) is not None}
    session_id = meta.get("artifact_id") or None
    return build_document(
        steps,
        agent=AgentMetadata(
            name=AGENT_NAME,
            version=str(agent_version or meta.get("version") or "unknown"),
            model=ModelMetadata(name=model) if model else None,
            extensions={HOLMESGPT_EXTENSION: settings} if settings else None,
        ),
        trajectory_id=trajectory_id or session_id or fallback_id,
        session_id=session_id,
        extensions={HOLMESGPT_EXTENSION: root},
    )


def convert_file(
    session_file: Path | str, *, agent_version: str | None = None, trajectory_id: str | None = None
) -> AtifTrajectoriesDocument:
    """Convert one ``holmesgpt_transcript.jsonl``."""
    path = Path(session_file)
    return convert_records(
        _load_jsonl(path), agent_version=agent_version, trajectory_id=trajectory_id, fallback_id=path.stem
    )
