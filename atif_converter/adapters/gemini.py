"""
Gemini CLI -> ATIF v2 adapter.

A clean port of Harbor's ``GeminiCli._convert_gemini_to_atif`` and
``_load_gemini_session`` (see ``atif_converter/UPSTREAM.md``) into
standalone, pure functions with no dependency on ``harbor`` or
``BaseInstalledAgent``.

The conversion reads the Gemini CLI **session JSON** that the geminicli client
archives into ``<run_dir>/sessions/YYYY/MM/DD/session-<id>.json``.

Two on-disk shapes are handled (``_load_gemini_session`` normalizes both to the
legacy ``{sessionId, messages:[...]}`` form):

- **Legacy single-JSON** (what SREGym currently archives): one JSON object with
  a ``messages`` array.
- **JSONL** (Gemini CLI v0.40+): one record per line with ``message_update`` /
  ``$rewindTo`` / ``$set`` records that are replayed into messages.

Message schema:

    {"type": "user", "content": "...", "timestamp": "..."}
    {"type": "gemini", "content": "...", "model": "gemini-2.5-pro",
     "thoughts": [{"subject": "...", "description": "..."}],
     "toolCalls": [{"id": "...", "name": "...", "args": {...},
        "result": [{"functionResponse": {"response": {"output": "..."}}}]}],
     "tokens": {"input": N, "output": N, "cached": N, "thoughts": N, "tool": N}}

Deliberate simplifications vs. Harbor (matching our other adapters):

- No multimodal image extraction (Harbor writes base64 images to an ``images/``
  dir). SRE diagnosis runs are text/tool-output only; image parts fold to a
  ``[image]`` text placeholder to keep the adapter pure/side-effect-free.
- No cost computation (Harbor backs cost out of LiteLLM pricing). ``total_cost_usd``
  is left ``None`` (session has no cost field), same as codex.

Tokens: ``output_tokens`` counts output plus thoughts (as Harbor's completion
count did) and ``reasoning_tokens`` reports the thoughts part; ``input_tokens``
includes tool-use prompt tokens, whose own count is kept in the
``org.sregym.gemini`` step extension.
"""

from __future__ import annotations

import json
import logging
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

from ._common import _stringify, _sum_tokens
from ._v2 import build_document, timestamp, tool_name, unique_id

logger = logging.getLogger(__name__)

AGENT_NAME = "gemini"
# Token counts v2 has no field for (tool-use prompt tokens).
GEMINI_EXTENSION = "org.sregym.gemini"


# --------------------------------------------------------------------------- #
# Session loading (legacy JSON + JSONL) — ported from Harbor
# --------------------------------------------------------------------------- #
def _merge_message_update(message: dict[str, Any], update: dict[str, Any]) -> None:
    """Apply a Gemini JSONL ``message_update`` record to a message record."""
    for key, value in update.items():
        if key in {"type", "id"}:
            continue
        current = message.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            current.update(value)
        else:
            message[key] = value


def _load_gemini_session(path: Path) -> dict[str, Any] | None:
    """Load a Gemini session file, normalizing JSONL to the legacy shape."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.debug("Error reading Gemini session %s: %s", path, exc)
        return None
    if not text.strip():
        return None

    # Legacy single-JSON blob.
    try:
        data = json.loads(text)
        if isinstance(data, dict) and "messages" in data:
            return data
    except json.JSONDecodeError:
        pass

    # JSONL: replay message / message_update / $rewindTo / $set records.
    metadata: dict[str, Any] = {}
    message_ids: list[str] = []
    messages_by_id: dict[str, dict[str, Any]] = {}
    pending_updates: dict[str, list[dict[str, Any]]] = {}

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue

        if "$rewindTo" in record:
            rewind_id = record["$rewindTo"]
            if rewind_id in message_ids:
                idx = message_ids.index(rewind_id)
                for removed in message_ids[idx:]:
                    messages_by_id.pop(removed, None)
                    pending_updates.pop(removed, None)
                del message_ids[idx:]
            else:
                message_ids.clear()
                messages_by_id.clear()
                pending_updates.clear()
        elif "$set" in record and isinstance(record["$set"], dict):
            metadata.update(record["$set"])
        elif record.get("type") in {"user", "gemini"}:
            mid = record.get("id")
            if isinstance(mid, str) and mid in messages_by_id:
                message = messages_by_id[mid]
                message.update(record)
            else:
                message = record
                if isinstance(mid, str):
                    message_ids.append(mid)
                    messages_by_id[mid] = message
            if isinstance(mid, str):
                for update in pending_updates.pop(mid, []):
                    _merge_message_update(message, update)
        elif record.get("type") == "message_update":
            mid = record.get("id")
            if isinstance(mid, str) and mid in messages_by_id:
                _merge_message_update(messages_by_id[mid], record)
            elif isinstance(mid, str):
                pending_updates.setdefault(mid, []).append(record)
        elif "sessionId" in record:
            for k, v in record.items():
                if k != "messages":
                    metadata[k] = v

    if not message_ids and not metadata:
        return None

    result: dict[str, Any] = {
        "sessionId": metadata.get("sessionId", "unknown"),
        "messages": [messages_by_id[mid] for mid in message_ids],
    }
    for k, v in metadata.items():
        if k not in ("sessionId", "messages"):
            result[k] = v
    return result


# --------------------------------------------------------------------------- #
# Content helpers
# --------------------------------------------------------------------------- #
def _extract_text(content: Any) -> str:
    """Extract text from a Gemini content field (str or list of parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return str(content) if content else ""


def _reasoning_from_thoughts(thoughts: list[dict[str, Any]] | None) -> str | None:
    """Join Gemini ``thoughts`` ({subject, description}) into reasoning text."""
    if not thoughts:
        return None
    parts: list[str] = []
    for thought in thoughts:
        subject = thought.get("subject", "")
        description = thought.get("description", "")
        if subject and description:
            parts.append(f"{subject}: {description}")
        elif description:
            parts.append(description)
    return "\n".join(parts) or None


def _observation_content(result: list[Any] | None) -> str | None:
    """Extract observation text from a toolCall ``result`` array.

    Image parts fold to a ``[image]`` placeholder rather than being
    saved to disk (adapter stays pure); add real image handling only if a run
    actually produces images.
    """
    if not result:
        return None
    text_output: str | None = None
    has_image = False
    for res_item in result:
        if not isinstance(res_item, dict):
            continue
        func_resp = res_item.get("functionResponse", {})
        response = func_resp.get("response", {})
        output = response.get("output")
        if output:
            text_output = output if isinstance(output, str) else _stringify(output)
        for part in func_resp.get("parts", []) or []:
            if isinstance(part, dict) and part.get("inlineData"):
                has_image = True
    if has_image and text_output:
        return f"{text_output}\n[image]"
    if has_image:
        return "[image]"
    return text_output


# --------------------------------------------------------------------------- #
# Conversion — ported from Harbor's _convert_gemini_to_atif
# --------------------------------------------------------------------------- #
def _metrics(tokens: Any) -> tuple[StepMetrics | None, dict[str, Any] | None]:
    """Step metrics from a message's ``tokens``, plus counts v2 has no field for"""
    if not isinstance(tokens, dict) or not tokens:
        return None, None
    thoughts_tokens = tokens.get("thoughts")
    tool_tokens = tokens.get("tool")
    values = {
        # toolUsePromptTokenCount describes tool results used as input.
        "input_tokens": _sum_tokens(tokens.get("input"), tool_tokens),
        "output_tokens": _sum_tokens(tokens.get("output"), thoughts_tokens),
        "cache_read_tokens": _sum_tokens(tokens.get("cached")),
        "reasoning_tokens": _sum_tokens(thoughts_tokens),
    }
    metrics = StepMetrics(**values) if any(v is not None for v in values.values()) else None
    tool = _sum_tokens(tool_tokens)
    return metrics, ({GEMINI_EXTENSION: {"tool_tokens": tool}} if tool is not None else None)


def _convert(gemini_trajectory: dict[str, Any], trajectory_id: str | None) -> AtifTrajectoriesDocument | None:
    session_id = gemini_trajectory.get("sessionId", "unknown")
    messages = gemini_trajectory.get("messages", [])
    if not messages:
        return None

    steps: list[Step] = []
    used_ids: set[str] = set()

    for message in messages:
        if not isinstance(message, dict):
            continue
        msg_type = message.get("type")
        created = timestamp(message.get("timestamp"))
        step_id = len(steps) + 1

        if msg_type == "user":
            text = _extract_text(message.get("content", ""))
            steps.append(
                Step(
                    step_id=step_id,
                    start_time=created,
                    source="user",
                    content=[ContentPart(type="text", text=text)] if text else [],
                )
            )

        elif msg_type == "gemini":
            actions: list[Action] = []
            for position, tc in enumerate(message.get("toolCalls") or []):
                raw_id = tc.get("id") if isinstance(tc.get("id"), str) else ""
                output = _observation_content(tc.get("result"))
                args = tc.get("args")
                actions.append(
                    Action(
                        action_id=unique_id(raw_id or f"{AGENT_NAME}_call_{step_id}_{position}", used_ids),
                        name=tool_name(tc.get("name")),
                        arguments=args if isinstance(args, dict) else ({} if not args else {"value": args}),
                        output=[ContentPart(type="text", text=output)] if output else [],
                    )
                )

            content: list[ContentPart] = []
            reasoning = _reasoning_from_thoughts(message.get("thoughts"))
            if reasoning:
                content.append(ContentPart(type="reasoning", reasoning=ReasoningContent(text=reasoning)))
            text = _extract_text(message.get("content", ""))
            if text:
                content.append(ContentPart(type="text", text=text))
            content += [ContentPart(type="action", action_id=a.action_id) for a in actions]

            metrics, extensions = _metrics(message.get("tokens"))
            model_name = message.get("model")
            steps.append(
                Step(
                    step_id=step_id,
                    start_time=created,
                    source="agent",
                    model=ModelMetadata(name=model_name) if isinstance(model_name, str) and model_name else None,
                    content=content,
                    actions=actions,
                    metrics=metrics,
                    extensions=extensions,
                )
            )

    if not steps:
        return None

    default_model = next((s.model for s in steps if s.source == "agent" and s.model), None)
    session = session_id if isinstance(session_id, str) and session_id else "unknown"
    return build_document(
        steps,
        agent=AgentMetadata(
            name=AGENT_NAME,
            version="unknown",
            model=default_model.model_copy() if default_model else None,
        ),
        trajectory_id=trajectory_id or session,
        session_id=session,
    )


# --------------------------------------------------------------------------- #
# Public entrypoint
# --------------------------------------------------------------------------- #
def convert_file(session_file: Path | str, *, trajectory_id: str | None = None) -> AtifTrajectoriesDocument | None:
    """Convert one Gemini CLI session JSON or JSONL file to an ATIF v2 document."""
    session_file = Path(session_file)
    gemini_trajectory = _load_gemini_session(session_file)
    if gemini_trajectory is None:
        logger.debug("Could not parse Gemini session at %s", session_file)
        return None
    return _convert(gemini_trajectory, trajectory_id)
