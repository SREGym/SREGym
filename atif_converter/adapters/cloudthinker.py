"""CloudThinker -> ATIF v2 adapter.

CloudThinker is a hosted multi-agent system driven through its own CLI, so --
unlike claudecode/codex/opencode/copilot -- there is **no Harbor converter to
port**. This adapter is bespoke, built from the session file the CloudThinker
SREGym driver writes (``clients/cloudthinker/driver.py::write_session``).

Input: ``cloudthinker_session.json`` in the run directory.

    {"schema": "cloudthinker_session/v1",
     "problem_id": ..., "agent": "cloudthinker", "selection": ...,
     "prompt_mode": ..., "memory_arm": ...,
     "stages": [{"name": "diagnosis", "conversation_id": ..., "submitted": ...,
                 "rows_at_submission": N}, ...],
     "conversations": [{"conversation_id": ..., "records": [row, ...]}]}

Each record is one message component read from the platform's own tables:
``role`` is ``user`` or the assistant's name, ``component_type`` is TEXT,
THINKING or TOOL, and the TOOL columns carry
``tool_name``/``tool_input``/``tool_output``/``tool_reasoning``/``tool_runtime``.

Key facts (confirmed against a real run):

- **A stage resumes the previous stage's conversation.** The mitigation turn
  continues the diagnosis conversation, so the transcript is converted once per
  conversation and split into stages by ``rows_at_submission`` -- the row count
  the driver recorded when that stage submitted. A stage without a watermark
  takes everything left in its conversation.
- **User text lives on the message row**, not in a component: a user message
  owns no component row, so ``message_content`` is the step text whenever
  ``component_type`` is null.
- **One agent message is one step.** Its THINKING component is the reasoning,
  its TEXT components are the text, and its TOOL components are the step's
  actions, each with its output attached.
- **The tables carry no token usage**, so per-step metrics are omitted and the
  aggregate carries only the step count.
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
)

from ._v2 import build_document

logger = logging.getLogger(__name__)

AGENT_NAME = "cloudthinker"
SESSION_SCHEMA = "cloudthinker_session/v1"
SESSION_FILENAME = "cloudthinker_session.json"
# Stage split, model selection and experiment arms. Per-tool details live here too.
CLOUDTHINKER_EXTENSION = "org.sregym.cloudthinker"

_USER_ROLE = "user"
_TEXT = "TEXT"
_THINKING = "THINKING"
_TOOL = "TOOL"


def _clean(value: Any) -> str:
    """Text of a component column, or "" -- never the string "None"."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False)


def _timestamp(value: Any) -> str | None:
    """RFC 3339 UTC time ("...Z") for a row's ``created_at``, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _arguments(value: Any) -> dict[str, Any]:
    """ATIF tool arguments, which must be an object."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {"value": value}
        if isinstance(decoded, dict):
            return decoded
        return {"value": decoded}
    return {}


def _tool_extensions(row: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Platform details of one tool call that v2 has no field for."""
    details: dict[str, Any] = {}
    reasoning = _clean(row.get("tool_reasoning"))
    if reasoning:
        details["reasoning"] = reasoning
    if row.get("tool_runtime") is not None:
        details["runtime_s"] = row["tool_runtime"]
    if row.get("approval_status"):
        details["approval_status"] = row["approval_status"]
    if row.get("is_completed") is False:
        details["is_completed"] = False
    return {CLOUDTHINKER_EXTENSION: details} if details else None


def _group_by_message(records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Rows grouped by owning message, in first-seen order.

    The SQL orders by ``(created_at, position)``, so first-seen order is
    conversation order; several rows of one message are its components.
    """
    groups: list[list[dict[str, Any]]] = []
    index: dict[str, list[dict[str, Any]]] = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        key = str(row.get("message_id") or f"row-{len(groups)}-{len(index)}")
        group = index.get(key)
        if group is None:
            group = []
            index[key] = group
            groups.append(group)
        group.append(row)
    return groups


def _steps_from_records(records: list[dict[str, Any]], start_step_id: int, used_ids: set[str]) -> list[Step]:
    """One conversation's rows -> ATIF steps, ids sequential from ``start_step_id``."""
    steps: list[Step] = []
    step_id = start_step_id

    for rows in _group_by_message(records):
        head = rows[0]
        role = _clean(head.get("role")).lower()
        timestamp = _timestamp(head.get("created_at"))

        if role == _USER_ROLE:
            text = ""
            for row in rows:
                text = _clean(row.get("message_content")) or _clean(row.get("text"))
                if text:
                    break
            if not text:
                continue
            steps.append(
                Step(
                    step_id=step_id,
                    source="user",
                    content=[ContentPart(type="text", text=text)],
                    start_time=timestamp,
                    end_time=timestamp,
                )
            )
            step_id += 1
            continue

        text_parts = [_clean(row.get("text")) for row in rows if _clean(row.get("component_type")).upper() == _TEXT]
        thinking = [
            _clean(row.get("thinking")) for row in rows if _clean(row.get("component_type")).upper() == _THINKING
        ]
        tool_rows = [row for row in rows if _clean(row.get("tool_name"))]

        actions: list[Action] = []
        for position, row in enumerate(tool_rows):
            call_id = _clean(row.get("tool_call_id")) or f"{AGENT_NAME}_call_{step_id}_{position}"
            # Action ids must be unique in a trajectory.
            unique_id, n = call_id, 1
            while unique_id in used_ids:
                unique_id, n = f"{call_id}_{n}", n + 1
            used_ids.add(unique_id)
            output = _clean(row.get("tool_output"))
            actions.append(
                Action(
                    action_id=unique_id,
                    name=_clean(row.get("tool_name")),
                    arguments=_arguments(row.get("tool_input")),
                    output=[ContentPart(type="text", text=output)] if output else [],
                    errored=True if row.get("is_completed") is False else None,
                    extensions=_tool_extensions(row),
                )
            )

        message = "\n".join(part for part in text_parts if part)
        reasoning = "\n".join(part for part in thinking if part)
        if not message and not reasoning and not actions:
            # A component row with nothing on it (e.g. an interrupted turn) is
            # not a step; emitting an empty one would shift every later step_id.
            continue

        content: list[ContentPart] = []
        if reasoning:
            content.append(ContentPart(type="reasoning", reasoning=ReasoningContent(text=reasoning)))
        if message:
            content.append(ContentPart(type="text", text=message))
        content += [ContentPart(type="action", action_id=a.action_id) for a in actions]
        steps.append(
            Step(
                step_id=step_id,
                source="agent",
                content=content,
                actions=actions,
                start_time=timestamp,
                end_time=timestamp,
            )
        )
        step_id += 1

    return steps


def _convert(session: dict[str, Any]) -> tuple[list[Step], list[dict[str, Any]]] | None:
    """Split the session's conversations into staged ATIF steps.

    Returns (steps, stage_summaries) or None when nothing is convertible.
    """
    stages = session.get("stages")
    if not isinstance(stages, list) or not stages:
        return None

    conversations: dict[str, list[dict[str, Any]]] = {}
    for entry in session.get("conversations") or []:
        if not isinstance(entry, dict) or not entry.get("conversation_id"):
            continue
        records = entry.get("records")
        conversations[str(entry["conversation_id"])] = records if isinstance(records, list) else []

    steps: list[Step] = []
    summaries: list[dict[str, Any]] = []
    consumed: dict[str, int] = {}
    used_ids: set[str] = set()

    for stage in stages:
        if not isinstance(stage, dict):
            continue
        conversation_id = str(stage.get("conversation_id") or "")
        rows = conversations.get(conversation_id, [])
        start = consumed.get(conversation_id, 0)
        watermark = stage.get("rows_at_submission")
        end = len(rows) if not isinstance(watermark, int) else watermark
        end = max(start, min(end, len(rows)))
        consumed[conversation_id] = end

        chunk = rows[start:end]
        first_step = len(steps) + 1
        steps.extend(_steps_from_records(chunk, first_step, used_ids))
        summaries.append(
            {
                "stage": stage.get("name"),
                "conversation_id": conversation_id or None,
                "first_step": first_step if len(steps) >= first_step else None,
                "last_step": len(steps) if len(steps) >= first_step else None,
                "rows": len(chunk),
                "submitted": bool(stage.get("submitted")),
            }
        )

    if not steps:
        return None
    return steps, summaries


def convert_file(session_file: Path | str, *, trajectory_id: str | None = None) -> AtifTrajectoriesDocument | None:
    """
    Convert one CloudThinker session file to an ATIF v2 document.

    The tables carry no token usage, so the totals hold only the step count.
    """
    path = Path(session_file)
    try:
        session = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Could not read CloudThinker session %s: %s", path, exc)
        return None
    if not isinstance(session, dict) or session.get("schema") != SESSION_SCHEMA:
        return None

    converted = _convert(session)
    if converted is None:
        logger.debug("No convertible messages in CloudThinker session %s", path)
        return None
    steps, summaries = converted

    meta: dict[str, Any] = {
        "stages": summaries,
        "selection": session.get("selection") or None,
        "prompt_mode": session.get("prompt_mode") or None,
        "memory_arm": session.get("memory_arm") or None,
    }
    # The diagnosis boundary is the last step of the diagnosis stage, unless that
    # stage is the whole run. The generic "Submission received" scan does not
    # apply: the driver submits to the conductor, not through a tool call.
    if len(summaries) > 1 and summaries[0].get("last_step"):
        meta["diagnosis_submitted_step"] = summaries[0]["last_step"]

    session_id = session.get("problem_id") if isinstance(session.get("problem_id"), str) else None
    selection = session.get("selection") if isinstance(session.get("selection"), str) else None
    return build_document(
        steps,
        agent=AgentMetadata(
            name=AGENT_NAME,
            version="unknown",
            model=ModelMetadata(name=selection) if selection else None,
        ),
        trajectory_id=trajectory_id or session_id or path.stem,
        session_id=session_id or None,
        extensions={CLOUDTHINKER_EXTENSION: meta},
    )
