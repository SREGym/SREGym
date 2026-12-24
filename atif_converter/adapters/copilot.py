"""Copilot CLI -> ATIF v2 adapter.

A clean port of Harbor's ``CopilotCli._convert_jsonl_to_trajectory`` and its
helpers (upstream commit ``fd1a8ea``, ``src/harbor/agents/installed/copilot_cli.py``;
see ``atif_converter/UPSTREAM.md``) into standalone, pure functions
with no dependency on ``harbor`` or ``BaseInstalledAgent``.

The conversion reads the Copilot CLI **JSONL** output (``copilot-cli.jsonl``,
produced by ``copilot --output-format json`` and captured by the copilot
client) and produces one ATIF v2 document.

``copilot --output-format json`` emits one of two event shapes depending on the
underlying model, and both are handled side by side:

- **Flat schema** (Anthropic models): ``message`` / ``tool_use`` /
  ``tool_result`` / ``usage`` events.
- **Session-event schema** (OpenAI/GPT models): namespaced ``assistant.message``
  / ``user.message`` / ``tool.execution_start`` / ``tool.execution_complete`` /
  ``result`` events with the payload wrapped in a ``data`` object.

Key behavior ported from Harbor:

- **tool-result matching**: a tool result arrives in a separate event from its
  call, so each issuing step is registered by tool-call id (``call_id_map``) and
  the result is matched back to it (position is unreliable — a turn's parallel
  results may be interleaved).
- **stderr tolerance**: the run merges stderr into the JSONL file (``2>&1``), so
  non-JSON lines are skipped (and counted) rather than treated as an error.
- **salvage**: an event that fails to convert is preserved as a minimal step
  (raw payload + parse error in the ``org.sregym.copilot`` extension) instead of
  being dropped.
- **cost**: Copilot's flat/GPT streams do not report a per-run USD cost, so
  ``total_cost_usd`` is left unset; the terminal ``result`` summary is preserved
  in the trajectory's ``org.sregym.copilot`` extension (``result``).
- **totals** come from the usage events (which need not sit on a step), so they
  are set explicitly rather than summed from step metrics.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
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

from ._common import _load_jsonl, _sum_tokens
from ._v2 import TOKENS_EXTENSION, _keep_inclusive, build_document, timestamp, tool_name, unique_id

logger = logging.getLogger(__name__)

AGENT_NAME = "copilot"
SESSION_ID = "copilot-cli"
# Copilot fields v2 has no place for: per-message/tool extras, the final
# ``result`` summary, and salvaged events.
COPILOT_EXTENSION = "org.sregym.copilot"
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


# --------------------------------------------------------------------------- #
# Content extraction helpers (ported verbatim from Harbor's static methods)
# --------------------------------------------------------------------------- #
def _flatten_content(content: Any) -> str:
    """Flatten string-or-multimodal message content to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    if isinstance(content, dict):
        text = content.get("text", "")
        return text if isinstance(text, str) else str(content)
    return str(content)


def _normalize_tool_arguments(arguments: Any) -> dict[str, Any]:
    """Normalize a tool call's arguments to a dict.

    Copilot sends a dict for most tools but a raw string for some (e.g.
    ``apply_patch``'s patch text); the string is preserved under ``value``
    rather than dropped.
    """
    if isinstance(arguments, dict):
        return arguments
    if arguments is None:
        return {}
    return {"value": arguments}


def _stringify_tool_result(result: Any) -> str:
    """Reduce a ``tool.execution_complete`` result (or ``error``) to text.

    A recognized text key supplies the human-readable body, but the remaining
    keys (e.g. ``stderr``, ``exitCode``, an error ``code``) are appended as a
    JSON tail so siblings are preserved rather than dropped. With no text key the
    whole object is dumped.
    """
    if isinstance(result, dict):
        body = ""
        body_key = None
        for key in ("content", "output", "stdout", "text", "message"):
            value = result.get(key)
            if isinstance(value, str) and value:
                body, body_key = value, key
                break
        if not body:
            return json.dumps(result, ensure_ascii=False)
        remainder = {k: v for k, v in result.items() if k != body_key}
        if remainder:
            return f"{body}\n{json.dumps(remainder, ensure_ascii=False)}"
        return body
    return _flatten_content(result)


def _ext(details: dict[str, Any] | None) -> dict[str, dict[str, Any]] | None:
    return {COPILOT_EXTENSION: details} if details else None


def _model(name: Any) -> ModelMetadata | None:
    return ModelMetadata(name=name) if isinstance(name, str) and name else None


def _text(text: str) -> list[ContentPart]:
    return [ContentPart(type="text", text=text)] if text else []


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _metrics(**tokens: Any) -> StepMetrics | None:
    values = {name: _int(value) for name, value in tokens.items()}
    if all(value is None for value in values.values()):
        return None
    metrics = StepMetrics(**values)
    # Check each call before summing: counts from another call can hide an invalid breakdown.
    _keep_inclusive(metrics)
    return metrics


@dataclass
class _State:
    steps: list[Step] = field(default_factory=list)
    next_id: int = 1
    used_ids: set[str] = field(default_factory=set)
    # Raw tool-call id -> its action, to attach results that arrive later.
    actions_by_call: dict[str, Action] = field(default_factory=dict)
    # Per-API-call usage, keyed by call id (or arrival order).
    call_metrics: dict[str | int, StepMetrics] = field(default_factory=dict)
    message_output_tokens: int | None = None
    result: dict[str, Any] | None = None

    def add(self, **kw: Any) -> Step:
        step = Step(step_id=self.next_id, **kw)
        self.steps.append(step)
        self.next_id += 1
        return step

    def action(self, call_id: Any, name: Any, arguments: Any) -> Action:
        raw = call_id if isinstance(call_id, str) and call_id else ""
        action = Action(
            action_id=unique_id(raw or f"{AGENT_NAME}_call_{self.next_id}", self.used_ids),
            name=tool_name(name),
            arguments=_normalize_tool_arguments(arguments),
        )
        if raw:
            self.actions_by_call[raw] = action
        return action

    def record_usage(self, key: str | int, metrics: StepMetrics) -> None:
        self.call_metrics[key] = metrics
        if self.steps and self.steps[-1].source == "agent":
            self.steps[-1].metrics = metrics


def _record_tool_result(
    state: _State,
    *,
    call_id: str | None,
    content: str,
    created: str | None,
    details: dict[str, Any] | None = None,
    errored: bool = False,
) -> None:
    """Attach a tool result to the action that issued the matching call.

    The result is matched back by id (a turn's parallel results may be
    interleaved or reordered, so position can't be relied on). A result with no
    matching call is kept as its own step rather than dropped.
    """
    owner = state.actions_by_call.get(call_id) if call_id else None
    if owner is not None:
        owner.output.extend(_text(content))
        if errored:
            owner.errored = True
        if details:
            owner.extensions = _ext({**((owner.extensions or {}).get(COPILOT_EXTENSION) or {}), "result": details})
        return
    # No issuing action: keep the result as its own step, with the id it named.
    if call_id:
        details = {"source_call_id": call_id, **(details or {})}
    state.add(
        source="agent",
        start_time=created,
        content=_text(content or "Tool result"),
        extensions=_ext(details),
    )


def _record_unparsed_event(state: _State, event: dict[str, Any], error: Exception) -> None:
    """Preserve an event that failed to convert as a minimal salvage step.

    The raw payload and parse error go in the extension (and any recoverable
    text becomes the step text), so partial data survives and is merely flagged.
    Built only from safe values so the salvage itself cannot raise.
    """
    event_type = event.get("type")
    source = "user" if isinstance(event_type, str) and event_type.startswith("user") else "agent"
    raw_content = event.get("content")
    if raw_content is None and isinstance(event.get("data"), dict):
        raw_content = event["data"].get("content")
    try:
        message = _flatten_content(raw_content) or "[unparsed Copilot event]"
    except Exception:
        message = "[unparsed Copilot event]"
    try:
        state.add(
            source=source,
            content=_text(message),
            extensions=_ext({"parse_error": str(error), "raw_event": event}),
        )
    except Exception:
        logger.debug("Could not salvage malformed Copilot event", exc_info=True)


# --------------------------------------------------------------------------- #
# JSONL reader (ported from Harbor's _read_copilot_cli_jsonl)
# --------------------------------------------------------------------------- #
def _read_copilot_cli_jsonl(jsonl_path: Path) -> list[dict[str, Any]]:
    """Read and parse the Copilot CLI JSONL output file.

    Skips non-JSON lines (the run merges stderr into this file via ``2>&1``) and
    logs a single sample so the loss is observable. Never raises.
    """
    try:
        text = jsonl_path.read_text(encoding="utf-8")
    except OSError as ex:
        logger.debug("Error reading Copilot CLI trajectory file %s: %s", jsonl_path, ex)
        return []

    if text.startswith("Error: No authentication information found"):
        logger.error("Copilot CLI authentication error:\n%s", text)
        return []

    raw_events: list[dict[str, Any]] = []
    dropped_count = 0
    first_dropped: str | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw_events.append(json.loads(line))
        except json.JSONDecodeError:
            dropped_count += 1
            if first_dropped is None:
                first_dropped = line
            continue

    if dropped_count:
        logger.debug(
            "Skipped %d non-JSON line(s) in Copilot CLI output file %s. First (truncated): %s",
            dropped_count,
            jsonl_path,
            (first_dropped or "")[:500],
        )
    if not raw_events and text.strip():
        logger.debug(
            "Copilot CLI output file %s contained no valid JSON. Raw content (first 500 chars): %s",
            jsonl_path,
            text[:500],
        )
    return raw_events


# --------------------------------------------------------------------------- #
# Main conversion (ported from Harbor's _convert_jsonl_to_trajectory)
# --------------------------------------------------------------------------- #
def _handle_event(state: _State, event: dict[str, Any], skipped: dict[str, int]) -> None:
    event_type = event.get("type")
    created = timestamp(event.get("timestamp"))

    # --- message (flat schema) ---
    if event_type == "message":
        source = "agent" if event.get("role", "user") == "assistant" else "user"
        state.add(
            source=source,
            start_time=created,
            content=_text(_flatten_content(event.get("content", ""))),
            model=_model(event.get("model")) if source == "agent" else None,
        )

    # --- tool_use (flat schema) ---
    elif event_type == "tool_use":
        tool_name = event.get("name", "")
        action = state.action(event.get("id"), tool_name, event.get("input", {}))
        state.add(
            source="agent",
            start_time=created,
            content=[*_text(f"Executed {tool_name}"), ContentPart(type="action", action_id=action.action_id)],
            actions=[action],
            model=_model(event.get("model")),
        )

    # --- tool_result (flat schema) ---
    elif event_type == "tool_result":
        details = {k: v for k, v in event.items() if k not in ("type", "timestamp", "tool_use_id", "content")}
        _record_tool_result(
            state,
            call_id=event.get("tool_use_id"),
            content=_flatten_content(event.get("content")),
            created=created,
            details=details or None,
        )

    # --- usage (flat schema) ---
    elif event_type == "usage":
        metrics = _metrics(
            input_tokens=event.get("input_tokens"),
            output_tokens=event.get("output_tokens"),
            cache_read_tokens=event.get("cached_input_tokens"),
        )
        if metrics is not None:
            state.record_usage(len(state.call_metrics), metrics)

    elif event_type == "assistant.usage":
        data = event["data"]
        key = data.get("apiCallId") or event.get("id") or len(state.call_metrics)
        metrics = _metrics(
            input_tokens=data.get("inputTokens"),
            output_tokens=data.get("outputTokens"),
            cache_read_tokens=data.get("cacheReadTokens"),
            cache_write_tokens=data.get("cacheWriteTokens"),
            reasoning_tokens=data.get("reasoningTokens"),
        )
        if metrics is not None:
            state.record_usage(key, metrics)

    # --- assistant.message (session-event schema) ---
    elif event_type == "assistant.message":
        data = event["data"]
        raw_content = data.get("content")
        actions = [
            state.action(request.get("toolCallId"), request.get("name", ""), request.get("arguments"))
            for request in data.get("toolRequests") or []
        ]
        output_tokens = data.get("outputTokens")
        state.message_output_tokens = _sum_tokens(state.message_output_tokens, output_tokens)

        # Copilot carries the turn's reasoning inline on ``reasoningText``
        # (grounded in real session output), mapped to a reasoning part. The
        # opaque/streamed variants (``reasoningText`` duplicates the standalone
        # ``assistant.reasoning`` event; ``reasoningOpaque`` is an encrypted echo)
        # are left out of the extension.
        reasoning_text = data.get("reasoningText") or None
        mapped_keys = {"content", "toolRequests", "outputTokens", "model", "reasoningText", "reasoningOpaque"}
        details = {k: v for k, v in data.items() if k not in mapped_keys} or None

        # Skip only a genuinely empty turn, not one whose content flattened
        # to "" (its tokens are already summed above).
        if not raw_content and not actions and not reasoning_text and not details:
            return

        content: list[ContentPart] = []
        if isinstance(reasoning_text, str):
            content.append(ContentPart(type="reasoning", reasoning=ReasoningContent(text=reasoning_text)))
        content += _text(_flatten_content(raw_content))
        content += [ContentPart(type="action", action_id=a.action_id) for a in actions]
        state.add(
            source="agent",
            start_time=created,
            content=content,
            actions=actions,
            model=_model(data.get("model")),
            metrics=_metrics(output_tokens=output_tokens),
            extensions=_ext(details),
        )

    # --- assistant.reasoning (session-event schema) ---
    # Duplicates the ``reasoningText`` already on the matching
    # ``assistant.message``; tallied so a shape change stays visible.
    elif event_type == "assistant.reasoning":
        skipped["assistant.reasoning"] = skipped.get("assistant.reasoning", 0) + 1

    # --- user.message (session-event schema) ---
    elif event_type == "user.message":
        data = event["data"]
        text = _flatten_content(data.get("content"))
        details = {k: v for k, v in data.items() if k != "content"} or None
        if text or details:
            state.add(source="user", start_time=created, content=_text(text), extensions=_ext(details))

    # --- tool.execution_complete (session-event schema) ---
    elif event_type == "tool.execution_complete":
        data = event["data"]
        text = _stringify_tool_result(data.get("result"))
        error = data.get("error")
        if error is not None:
            error_text = _stringify_tool_result(error)
            text = error_text if not text else f"{text}\n{error_text}"
        details = {k: v for k, v in data.items() if k not in ("result", "error", "toolCallId")} or None
        _record_tool_result(
            state,
            call_id=data.get("toolCallId"),
            content=text,
            created=created,
            details=details,
            errored=error is not None,
        )

    # --- result (session-event schema) ---
    elif event_type == "result":
        state.result = {k: v for k, v in event.items() if k not in ("type", "id", "parentId")} or None

    # Streaming/lifecycle events carry nothing the consolidated events don't
    # already provide. Tally unhandled types so a new type stays visible.
    else:
        key = event_type if isinstance(event_type, str) else "<missing>"
        skipped[key] = skipped.get(key, 0) + 1


def _convert_events(raw_events: list[dict[str, Any]]) -> _State | None:
    """Convert parsed Copilot CLI JSONL events into steps and usage."""
    if not raw_events:
        return None
    state = _State()
    skipped: dict[str, int] = {}
    failed_events = 0
    for event in raw_events:
        if not isinstance(event, dict):
            skipped["<non-object>"] = skipped.get("<non-object>", 0) + 1
            continue
        try:
            _handle_event(state, event, skipped)
        except Exception as exc:
            failed_events += 1
            logger.debug(
                "Salvaging a Copilot CLI event (type=%r) that failed to convert: %s",
                event.get("type"),
                exc,
                exc_info=True,
            )
            _record_unparsed_event(state, event, exc)

    if failed_events:
        logger.debug("Copilot CLI: salvaged %d event(s) that failed to convert", failed_events)
    if skipped:
        logger.debug("Copilot CLI: did not map %d event(s) of types %s", sum(skipped.values()), skipped)
    return state if state.steps else None


def _sum_usage(usage: Sequence[StepMetrics]) -> dict[str, int | None]:
    return {f"total_{name}": _sum_tokens(*(getattr(m, name) for m in usage)) for name in _TOKEN_FIELDS}


# --------------------------------------------------------------------------- #
# Public entrypoint
# --------------------------------------------------------------------------- #
def _telemetry_usage(files: Sequence[Path | str]) -> list[StepMetrics]:
    """Count native chat spans once, and keep incomplete usage for inspection."""
    fields = {
        "input_tokens": ("gen_ai.usage.input_tokens",),
        "output_tokens": ("gen_ai.usage.output_tokens",),
        "cache_read_tokens": ("gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_read_input_tokens"),
        "cache_write_tokens": ("gen_ai.usage.cache_creation.input_tokens",),
        "reasoning_tokens": ("gen_ai.usage.reasoning.output_tokens", "gen_ai.usage.reasoning_tokens"),
    }
    usage: list[StepMetrics] = []
    seen: set[str | int] = set()
    for file in files:
        for event in _load_jsonl(Path(file)):
            if not isinstance(event, dict):
                continue
            attrs = event.get("attributes")
            if not isinstance(attrs, dict) or attrs.get("gen_ai.operation.name") not in (None, "chat"):
                continue
            span_id = event.get("span_id") or event.get("spanId")
            if not isinstance(span_id, (str, int)):
                span_id = None
            if span_id and span_id in seen:
                continue
            metrics = _metrics(
                **{name: next((attrs[key] for key in keys if key in attrs), None) for name, keys in fields.items()}
            )
            if metrics is None:
                continue
            usage.append(metrics)
            # A breakdown with neither parent total should not hide a later complete span.
            if span_id and (metrics.input_tokens is not None or metrics.output_tokens is not None):
                seen.add(span_id)
    return usage


def convert_file(
    session_file: Path | str,
    *,
    telemetry_files: Sequence[Path | str] = (),
    trajectory_id: str | None = None,
) -> AtifTrajectoriesDocument | None:
    """Convert CLI events and optional same-run OTel files to an ATIF v2 document.

    Telemetry replaces the final token fields it reports; it is not added to
    the CLI totals. Step metrics remain based on CLI events because span order
    does not reliably identify the corresponding step.
    """
    state = _convert_events(_read_copilot_cli_jsonl(Path(session_file)))
    if state is None:
        return None
    cli_usage = list(state.call_metrics.values())
    otel_usage = _telemetry_usage(telemetry_files)
    totals: dict[str, Any] = _sum_usage(cli_usage)
    if not cli_usage:
        totals["total_output_tokens"] = state.message_output_tokens
    totals.update({k: v for k, v in _sum_usage(otel_usage).items() if v is not None})
    # A CLI usage event or OTel span does not always have a corresponding ATIF step.
    withheld = {}
    for source, usage in (("cli", cli_usage), ("otel", otel_usage)):
        if parts := [
            m.extensions[TOKENS_EXTENSION] for m in usage if m.extensions and TOKENS_EXTENSION in m.extensions
        ]:
            withheld[f"withheld_{source}_usage"] = parts
    if withheld:
        totals["extensions"] = {TOKENS_EXTENSION: withheld}

    default_model = next((s.model for s in state.steps if s.source == "agent" and s.model), None)
    return build_document(
        state.steps,
        agent=AgentMetadata(
            name=AGENT_NAME,
            version="unknown",
            model=default_model.model_copy() if default_model else None,
        ),
        trajectory_id=trajectory_id or SESSION_ID,
        session_id=SESSION_ID,
        extensions=_ext({"result": state.result} if state.result else None),
        totals=totals,
    )
