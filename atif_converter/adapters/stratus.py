"""Stratus -> ATIF v2 adapter.

Stratus is SREGym's own LangGraph agent, so \u2014 unlike claudecode/codex/opencode/
copilot \u2014 there is **no Harbor converter to port**. This adapter is bespoke,
built from Stratus's emitted trajectory format.

Input: ``<ts>_<problem>_stratus_agent_trajectory.jsonl`` written by
``clients/stratus/stratus_agent/driver/driver.py::save_combined_trajectory``.
NDJSON:

    {"type":"metadata", "problem_id":..., "total_stages":N, "total_events":M, ...}
    {"type":"stage_start", "stage":"diagnosis", "num_events":K}
    {"type":"event", "stage":"diagnosis", "event_index":i, "num_steps":..,
     "submitted":bool, "rollback_stack":str, "messages":[...], "last_message":{...}}
    ... (more events, then more stages)

Key facts (confirmed against a real run):

- **Events are cumulative snapshots.** Stratus streams LangGraph state with
  ``stream_mode="values"``, so each event's ``messages`` is the full history so
  far. The **last event of each stage** holds that stage's complete history \u2014 we
  convert only that, per stage (iterating every snapshot would duplicate).
- **Stages are sequential phases** (``diagnosis``, ``mitigation_attempt_0``, ...).
  We concatenate them into one ATIF trajectory and record per-stage boundaries
  in the ``org.sregym.stratus`` extension (``stages``).
- **Messages** are LangChain-serialized: ``type`` is the class name
  (``SystemMessage`` / ``HumanMessage`` / ``AIMessage`` / ``ToolMessage``),
  ``content`` is the text, ``AIMessage.tool_calls`` = ``[{name, args, id}]``.
- **Tool results** (``ToolMessage``) carry ``tool_call_id`` when the emitter
  preserves it (post-fix runs); older runs lack it, so we fall back to
  **positional** matching (the N ToolMessages after an AIMessage map to its N
  tool_calls in order).
- **Token usage**: ``AIMessage.usage_metadata`` (input/output/total tokens) is
  serialized post-fix and mapped to ATIF ``StepMetrics`` (cache-write and
  reasoning tokens included); absent on older runs (metrics simply omitted).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from atif.v2 import Action, AgentMetadata, AtifTrajectoriesDocument, ContentPart, ModelMetadata, Step, StepMetrics

from ._common import _load_jsonl, _stringify
from ._v2 import build_document, tool_name, unique_id

logger = logging.getLogger(__name__)

AGENT_NAME = "stratus"
# Stage boundaries and submission flags. Tool-result names live here too.
STRATUS_EXTENSION = "org.sregym.stratus"


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _metrics_from_usage(usage: dict[str, Any] | None) -> StepMetrics | None:
    """Map a LangChain ``usage_metadata`` dict to ATIF ``StepMetrics`` (or None)."""
    if not isinstance(usage, dict) or not usage:
        return None
    details = usage.get("input_token_details")
    details = details if isinstance(details, dict) else {}
    output_details = usage.get("output_token_details")
    output_details = output_details if isinstance(output_details, dict) else {}
    input_tokens = _int_or_none(usage.get("input_tokens"))
    output_tokens = _int_or_none(usage.get("output_tokens"))
    cached = _int_or_none(details.get("cache_read"))
    if input_tokens is None and output_tokens is None and cached is None:
        return None
    return StepMetrics(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cached,
        cache_write_tokens=_int_or_none(details.get("cache_creation")),
        reasoning_tokens=_int_or_none(output_details.get("reasoning")),
    )


def _model_from_response(resp_meta: dict[str, Any] | None) -> ModelMetadata | None:
    if not isinstance(resp_meta, dict):
        return None
    name = resp_meta.get("model_name") or resp_meta.get("model")
    return ModelMetadata(name=name) if isinstance(name, str) and name else None


# --------------------------------------------------------------------------- #
# message -> step conversion
# --------------------------------------------------------------------------- #
def _msg_text(msg: dict[str, Any]) -> str:
    """Flatten a serialized message's content to text."""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(block.get("text", "") or _stringify(block))
            else:
                parts.append(str(block))
        return "\n".join(p for p in parts if p)
    return _stringify(content)


def _text_content(text: str) -> list[ContentPart]:
    return [ContentPart(type="text", text=text)] if text else []


def _tool_match_key(value: Any) -> str | int | None:
    """Match string and integer IDs without conflating 1, "1", and true."""
    if type(value) is int or (isinstance(value, str) and value):
        return value
    return None


def _actions_from_ai(msg: dict[str, Any], used_ids: set[str]) -> list[Action]:
    """Extract ATIF actions from a serialized AIMessage's ``tool_calls``."""
    actions: list[Action] = []
    for i, tc in enumerate(msg.get("tool_calls") or []):
        if not isinstance(tc, dict):
            continue
        raw_id = tc.get("id")
        call_id = raw_id if isinstance(raw_id, str) and raw_id else f"stratus_call_{i}"
        # Generated ids repeat per message, so make each one unique.
        args = tc.get("args")
        if not isinstance(args, dict):
            args = {} if args is None else {"value": args}
        actions.append(Action(action_id=unique_id(call_id, used_ids), name=tool_name(tc.get("name")), arguments=args))
    return actions


def _convert_messages(messages: list[dict[str, Any]], start_step_id: int, used_ids: set[str]) -> tuple[list[Step], int]:
    """
    Convert a stage's serialized messages into ATIF steps.

    Tool results become the output of the issuing action, matched by
    ``tool_call_id`` when present. Only results without an ID match positionally
    (the earliest action still waiting for a result). Returns (steps, next_step_id).
    """
    steps: list[Step] = []
    step_id = start_step_id
    # Raw tool_call_id -> action, for id-based matching (post-fix runs).
    by_call_id: dict[str | int, Action] = {}
    # Actions still waiting for a result, in emission order (positional fallback).
    waiting: list[Action] = []

    def _new_step(**kw: Any) -> Step:
        nonlocal step_id
        s = Step(step_id=step_id, **kw)
        steps.append(s)
        step_id += 1
        return s

    for msg in messages:
        mtype = msg.get("type")

        if mtype == "SystemMessage":
            _new_step(source="system", content=_text_content(_msg_text(msg)))

        elif mtype == "HumanMessage":
            _new_step(source="user", content=_text_content(_msg_text(msg)))

        elif mtype == "AIMessage":
            actions = _actions_from_ai(msg, used_ids)
            content = _text_content(_msg_text(msg))
            content += [ContentPart(type="action", action_id=a.action_id) for a in actions]
            _new_step(
                source="agent",
                content=content,
                actions=actions,
                model=_model_from_response(msg.get("response_metadata")),
                metrics=_metrics_from_usage(msg.get("usage_metadata")),
            )
            raw_ids = [tc.get("id") for tc in msg.get("tool_calls") or [] if isinstance(tc, dict)]
            for raw_id, action in zip(raw_ids, actions, strict=False):
                if (key := _tool_match_key(raw_id)) is not None:
                    by_call_id[key] = action
            waiting.extend(actions)

        elif mtype == "ToolMessage":
            text = _msg_text(msg)
            call_id = msg.get("tool_call_id")
            key = _tool_match_key(call_id)
            owner = by_call_id.get(key) if key is not None else None
            if owner is None and (call_id is None or call_id == ""):
                owner = waiting[0] if waiting else None
            if owner is not None:
                if owner in waiting:
                    waiting.remove(owner)
                if text:
                    owner.output.append(ContentPart(type="text", text=text))
                if msg.get("name"):
                    owner.extensions = {STRATUS_EXTENSION: {"tool_name": msg["name"]}}
            else:
                # Keep unmatched results without assigning them to another call.
                _new_step(
                    source="user",
                    content=_text_content(text or "Tool result"),
                    extensions={STRATUS_EXTENSION: {"unmatched_tool_result": True, "tool_call_id": call_id}},
                )

    return steps, step_id


# --------------------------------------------------------------------------- #
# main conversion
# --------------------------------------------------------------------------- #
def _convert(records: list[dict[str, Any]]) -> tuple[list[Step], list[dict[str, Any]]] | None:
    """Build ATIF steps from parsed trajectory records.

    Returns (steps, stage_summaries) or None if nothing convertible.
    """
    # Group events by stage in first-seen order.
    stage_order: list[str] = []
    events_by_stage: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if rec.get("type") != "event":
            continue
        stage = rec.get("stage", "unknown")
        if stage not in events_by_stage:
            events_by_stage[stage] = []
            stage_order.append(stage)
        events_by_stage[stage].append(rec)

    if not stage_order:
        return None

    steps: list[Step] = []
    stage_summaries: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    next_id = 1

    for stage in stage_order:
        events = events_by_stage[stage]
        # Cumulative snapshots -> the last event holds the full stage history.
        last = max(events, key=lambda e: e.get("event_index", 0))
        messages = last.get("messages") or []
        first_step = next_id
        stage_steps, next_id = _convert_messages(messages, next_id, used_ids)
        steps.extend(stage_steps)
        stage_summaries.append(
            {
                "stage": stage,
                "first_step": first_step,
                "last_step": next_id - 1,
                "num_steps": last.get("num_steps"),
                "submitted": bool(last.get("submitted", False)),
            }
        )

    if not steps:
        return None
    return steps, stage_summaries


def convert_file(session_file: Path | str, *, trajectory_id: str | None = None) -> AtifTrajectoriesDocument | None:
    """Convert one Stratus combined-trajectory JSONL file to an ATIF v2 document."""
    traj_file = Path(session_file)
    records = _load_jsonl(traj_file)
    if not records:
        return None

    metadata = next((r for r in records if r.get("type") == "metadata"), {})

    converted = _convert(records)
    if converted is None:
        logger.debug("No convertible events in Stratus trajectory %s", traj_file)
        return None
    steps, stage_summaries = converted

    stratus_meta: dict[str, Any] = {"stages": stage_summaries}
    # Run-level submitted = any stage submitted.
    stratus_meta["submitted"] = any(s["submitted"] for s in stage_summaries)
    # The diagnosis->mitigation boundary is explicit in Stratus's stage structure
    # (the generic "Submission received" marker doesn't apply — Stratus's submit
    # tool emits "Submission complete"). Record the last step of the diagnosis
    # stage as the boundary so consumers can split the two phases.
    diagnosis = next((s for s in stage_summaries if s["stage"] == "diagnosis"), None)
    if diagnosis is not None:
        stratus_meta["diagnosis_submitted_step"] = diagnosis["last_step"]

    session_id = metadata.get("problem_id") if isinstance(metadata.get("problem_id"), str) else None
    return build_document(
        steps,
        agent=AgentMetadata(name=AGENT_NAME, version="unknown"),
        trajectory_id=trajectory_id or session_id or traj_file.stem,
        session_id=session_id or None,
        extensions={STRATUS_EXTENSION: stratus_meta},
    )
