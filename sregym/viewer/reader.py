"""Prepare recorded ATIF v2 content for the trace reader, without interpreting it."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from atif.v2 import Action, AtifTrajectoriesDocument, ContentPart, Step, TrajectoryWithSteps

from sregym.traces.atif_v2 import root_entry, trajectory_metadata

from .catalog import Catalog

PAGE_SIZE = 25
PREVIEW_SIZE = 8000
TRACE_FILTERS = ("step_page", "focus", "search", "role", "tool", "stage", "mode")
READER_FIELDS = ("run", "doc", "tab", *TRACE_FILTERS)
# Parts shown elsewhere: reasoning has its own block, action parts point at the step's actions.
_MESSAGE_SKIP = {"reasoning", "action"}


def pretty(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def query_url(query: Mapping[str, str], **changes: Any) -> str:
    values = {**query, **changes}
    return "/?" + urlencode({key: value for key, value in values.items() if value is not None and value != ""})


def positive_integer(value: str | int | None, default: int = 1) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _media(part: ContentPart) -> str:
    source = part.source
    return (source.uri or source.filename or "unknown") if source else "unknown"


def content_text(value: str | list[ContentPart] | None) -> str:
    if isinstance(value, str):
        return value
    lines = []
    for part in value or []:
        if part.type == "text":
            lines.append(part.text or "")
        elif part.type == "reasoning":
            lines.append(part.reasoning.text if part.reasoning and part.reasoning.text else "")
        elif part.type == "data":
            lines.append(pretty(part.data))
        elif part.source is not None:
            lines.append(f"[{str(part.type).capitalize()}: {_media(part)}]")
        else:
            lines.append(f"[{str(part.type).capitalize()}]")
    return "\n".join(lines)


def message_parts(step: Step) -> list[ContentPart]:
    return [part for part in step.content or [] if part.type not in _MESSAGE_SKIP]


def reasoning_text(step: Step) -> str | None:
    texts = [
        part.reasoning.text
        for part in step.content or []
        if part.type == "reasoning" and part.reasoning and part.reasoning.text
    ]
    return "\n\n".join(texts) if texts else None


def primary_argument(arguments: Any) -> dict[str, str] | None:
    if not isinstance(arguments, dict):
        return None
    for key, label in (
        ("cmd", "Command"),
        ("command", "Command"),
        ("code", "Code"),
        ("query", "Query"),
        ("url", "URL"),
        ("input", "Input"),
    ):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return {"label": label, "text": value, "preview": value.strip()[:90].splitlines()[0]}
    return None


def select_document(document: AtifTrajectoriesDocument, key: str) -> TrajectoryWithSteps:
    """The root trajectory for an empty key, otherwise the trajectory with that id."""
    if not key:
        return root_entry(document)
    for entry in document.trajectories:
        if entry.trajectory_id == key:
            return entry
    raise ValueError("The subagent trajectory does not exist.")


def display_steps(root: AtifTrajectoriesDocument, entry: TrajectoryWithSteps) -> tuple[list[Step], bool]:
    """Return the steps to display and whether inherited context is missing."""
    if entry.trajectory.parent_steps_excluded:
        try:
            return root.resolve_delta_steps(entry.trajectory_id), False
        except (KeyError, ValueError):
            # A trace may refer to a parent stored in a different document.
            return entry.steps, True
    return entry.steps, False


def _actions(step: Step) -> list[Action]:
    return list(step.actions or [])


def field_value(step: Step, field: str) -> str | list[ContentPart] | None:
    try:
        if field == "message":
            return message_parts(step)
        if field == "reasoning":
            return reasoning_text(step)
        if field == "metrics":
            return pretty(step.metrics.model_dump(mode="json", exclude_none=True)) if step.metrics else None
        if field == "extensions":
            return pretty(step.extensions) if step.extensions else None
        kind, _, suffix = field.partition("-")
        index = int(suffix)
        if index < 0:
            raise IndexError
        if kind == "arguments":
            return pretty(_actions(step)[index].arguments)
        if kind == "output":
            return list(_actions(step)[index].output or [])
    except (ValueError, IndexError) as exc:
        raise ValueError("The selected field does not exist.") from exc
    raise ValueError("The selected field does not exist.")


def stage_name(metadata: Mapping[str, Any], step_id: int) -> str:
    stages = metadata.get("stages")
    if isinstance(stages, list):
        for stage in stages:
            if not isinstance(stage, dict):
                continue
            first, last = stage.get("first_step"), stage.get("last_step")
            if isinstance(first, int) and isinstance(last, int) and first <= step_id <= last:
                return str(stage.get("stage", "Unknown"))
    boundary = metadata.get("diagnosis_submitted_step")
    if isinstance(boundary, int):
        return "Diagnosis" if step_id <= boundary else "After diagnosis submission"
    return "Unknown"


def _step_meta(step: Step, default_model: str | None) -> str:
    model = step.model.name if step.model and step.model.name else default_model
    parts = [model] if model else []
    if step.model and step.model.reasoning_effort:
        parts.append(f"Effort {step.model.reasoning_effort}")
    if step.original_trajectory_id:
        parts.append(f"Copied from {step.original_trajectory_id}")
    return " · ".join(str(part) for part in parts)


class TraceReader:
    """Build one trajectory's template context, retaining complete-content links."""

    def __init__(self, root: AtifTrajectoriesDocument, path: Path, catalog: Catalog, query: Mapping[str, str]):
        self.root = root
        self.path = path
        self.catalog = catalog
        self.query = query
        self.doc_key = query.get("doc", "")
        self.document = select_document(root, self.doc_key)
        # Stage boundaries refer to step IDs in the selected trajectory only.
        self.metadata = trajectory_metadata(self.document.trajectory)
        self.steps, self.missing_parent_context = display_steps(root, self.document)
        agent = self.document.trajectory.agent
        self.default_model = agent.model.name if agent and agent.model else None

    def _link(self, **changes: Any) -> str:
        return query_url(self.query, **{**dict.fromkeys(TRACE_FILTERS), **changes})

    def _children(self, action_id: str | None = None) -> list[TrajectoryWithSteps]:
        return [
            entry
            for entry in self.root.trajectories
            if entry.trajectory.parent_trajectory_id == self.document.trajectory_id
            and (action_id is None or entry.trajectory.parent_action_id == action_id)
        ]

    def _block(
        self, value: str | list[ContentPart] | None, step: Step, field: str, *, label: str | None = None
    ) -> dict:
        text = content_text(value)
        parameters = {**self.query, "doc": self.doc_key, "step": step.step_id, "field": field}
        image_parameters = {key: parameters[key] for key in ("run", "doc", "step", "field")}
        images = [
            {
                "path": _media(part),
                "url": "/image?" + urlencode({**image_parameters, "part": index})
                if "://" not in _media(part)
                else None,
            }
            for index, part in enumerate(value if isinstance(value, list) else [])
            if part.type == "image"
        ]
        needle = self.query.get("search", "").casefold()
        return {
            "text": text[:PREVIEW_SIZE],
            "truncated": len(text) > PREVIEW_SIZE,
            "matched": bool(needle) and needle in text.casefold(),
            "label": label or field.split("-")[0].capitalize(),
            "url": "/text?" + urlencode(parameters),
            "images": images,
        }

    def _matches(self, step: Step) -> bool:
        actions = _actions(step)
        if self.query.get("mode") == "tools" and not actions:
            return False
        if self.query.get("role") and self.query["role"] != step.source:
            return False
        if self.query.get("stage") and self.query["stage"] != stage_name(self.metadata, step.step_id):
            return False
        if self.query.get("tool") and self.query["tool"] not in {action.name for action in actions}:
            return False
        needle = self.query.get("search", "").casefold()
        if not needle:
            return True
        haystack = content_text(message_parts(step)) + (reasoning_text(step) or "")
        haystack += pretty([{"name": a.name, "arguments": a.arguments} for a in actions])
        haystack += "\n".join(content_text(list(action.output or [])) for action in actions)
        return needle in haystack.casefold()

    def _render_step(self, step: Step) -> dict:
        calls = []
        for index, action in enumerate(_actions(step)):
            field = f"arguments-{index}"
            primary = primary_argument(action.arguments)
            if primary:
                primary = {
                    **self._block(primary["text"], step, field, label=primary["label"]),
                    "preview": primary["preview"],
                }
            calls.append(
                {
                    "name": action.name,
                    "id": action.action_id,
                    "errored": action.errored,
                    "primary": primary,
                    "arguments": self._block(pretty(action.arguments), step, field),
                    "output": self._block(list(action.output or []), step, f"output-{index}")
                    if action.output
                    else None,
                    "refs": [
                        {"name": child.trajectory_id, "url": self._link(doc=child.trajectory_id)}
                        for child in self._children(action.action_id)
                    ],
                }
            )
        reasoning = reasoning_text(step)
        return {
            "step": step,
            "stage": stage_name(self.metadata, step.step_id),
            "meta": _step_meta(step, self.default_model),
            "message": self._block(message_parts(step), step, "message"),
            "reasoning": self._block(reasoning, step, "reasoning") if reasoning else None,
            "metrics": self._block(field_value(step, "metrics"), step, "metrics"),
            "extensions": self._block(field_value(step, "extensions"), step, "extensions"),
            "calls": calls,
        }

    def context(self) -> dict:
        document = self.document
        steps = [step for step in self.steps if self._matches(step)]
        pages = max(1, (len(steps) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(positive_integer(self.query.get("step_page")), pages)
        if self.query.get("focus"):
            focus = positive_integer(self.query["focus"])
            position = next((i for i, step in enumerate(steps) if step.step_id == focus), None)
            if position is not None:
                page = position // PAGE_SIZE + 1
        parent_id = document.trajectory.parent_trajectory_id
        has_parent = self.doc_key and any(entry.trajectory_id == parent_id for entry in self.root.trajectories)
        root_id = root_entry(self.root).trajectory_id
        return {
            "document": document,
            "trace_steps": self.steps,
            "missing_parent_context": self.missing_parent_context,
            "children": [
                {
                    "name": child.trajectory.agent.name if child.trajectory.agent else "Unknown",
                    "id": child.trajectory_id,
                    "url": self._link(doc=child.trajectory_id),
                }
                for child in self._children()
            ],
            "steps": [self._render_step(step) for step in steps[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]],
            "step_page": page,
            "step_pages": pages,
            "step_count": len(steps),
            "stage_options": sorted({stage_name(self.metadata, step.step_id) for step in self.steps}),
            "tool_options": sorted({action.name for step in self.steps for action in _actions(step) if action.name}),
            "parent_url": self._link(doc=parent_id if has_parent and parent_id != root_id else None),
            "metadata": pretty(document.trajectory.model_dump(mode="json", exclude_none=True))[:PREVIEW_SIZE],
        }
