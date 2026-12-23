"""Shared helpers for adapters that build ATIF v2 documents themselves."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import atif
from atif.v2 import (
    AgentMetadata,
    AtifTrajectoriesDocument,
    DocumentMeta,
    FinalMetrics,
    Session,
    SessionRecord,
    Step,
    Trajectory,
    TrajectoryWithSteps,
)

SCHEMA_VERSION = "ATIF-v2.0"
# v2 action names must be non-empty; the atif SDK's v1 upgrade uses the same name.
UNNAMED_TOOL = "unnamed_tool"
# Token counts that break v2's "input includes cache" rule are kept here instead.
TOKENS_EXTENSION = "org.sregym.tokens"


def root_entry(doc: AtifTrajectoriesDocument) -> TrajectoryWithSteps:
    """Find the single document root, which can reference a parent in another file."""
    ids = {entry.trajectory_id for entry in doc.trajectories}
    roots = [entry for entry in doc.trajectories if entry.trajectory.parent_trajectory_id not in ids]
    if len(roots) != 1:
        raise ValueError(f"The document has {len(roots)} roots, expected one.")
    return roots[0]


def timestamp(value: Any) -> str | None:
    """RFC 3339 UTC time ("...Z") for an ISO 8601 string, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    elif parsed.utcoffset() == timedelta(0) and value.strip().endswith("Z"):
        return value.strip()  # already RFC 3339 UTC: keep its precision as written
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def tool_name(value: Any) -> str:
    """A tool's name, or ``unnamed_tool`` when it is missing or not a string."""
    return value if isinstance(value, str) and value else UNNAMED_TOOL


def _move_aside(metrics: Any, names: list[str]) -> None:
    kept = dict((metrics.extensions or {}).get(TOKENS_EXTENSION) or {})
    for name in names:
        value = getattr(metrics, name)
        if value is not None:
            kept[f"unpromoted_{name}"] = value
            setattr(metrics, name, None)
    metrics.extensions = {**(metrics.extensions or {}), TOKENS_EXTENSION: kept}


def _keep_inclusive(metrics: Any, prefix: str = "") -> None:
    """
    Move counts that are negative or don't fit inside their parent count to an extension.

    v2 counts cache reads and writes as part of ``input_tokens`` and reasoning
    as part of ``output_tokens``, and needs the parent count whenever a part is
    set. Some agents report input without cache, or a part without its parent;
    the atif SDK's v1 upgrade keeps such counts aside rather than writing an
    invalid document, and so does this.
    """
    if metrics is None:
        return
    # v2 counts and costs can't be negative. Keep a negative one aside too.
    negative = [
        name
        for name in type(metrics).model_fields
        if isinstance(value := getattr(metrics, name), int | float) and not isinstance(value, bool) and value < 0
    ]
    if negative:
        _move_aside(metrics, negative)
    for parent, parts in (
        ("input_tokens", ["cache_read_tokens", "cache_write_tokens"]),
        ("output_tokens", ["reasoning_tokens"]),
    ):
        names = [prefix + part for part in parts]
        values = [getattr(metrics, name) for name in names]
        if all(value is None for value in values):
            continue
        whole = getattr(metrics, prefix + parent)
        # A part set to 0 still needs its parent count.
        if whole is None or whole < sum(value or 0 for value in values):
            _move_aside(metrics, names)


def keep_tokens_inclusive(doc: AtifTrajectoriesDocument) -> AtifTrajectoriesDocument:
    """Apply v2's token rules (no negatives, parts fit inside input and output) to every metrics copy in ``doc``"""
    for entry in doc.trajectories:
        for step in entry.steps:
            _keep_inclusive(step.metrics)
            for action in step.actions:
                _keep_inclusive(action.metrics)
        _keep_inclusive(entry.trajectory.final_metrics, "total_")
    holders = [record.session for record in doc.sessions]
    if doc.meta.manifest is not None:
        holders += [preview.session for preview in doc.meta.manifest.sessions]
        holders += [preview.trajectory for preview in doc.meta.manifest.trajectories]
    for holder in holders:
        _keep_inclusive(getattr(holder, "final_metrics", None), "total_")
    return doc


def unique_id(candidate: str, used: set[str]) -> str:
    """``candidate``, suffixed if needed: v2 action ids must be unique in a trajectory."""
    result, n = candidate, 1
    while result in used:
        result, n = f"{candidate}_{n}", n + 1
    used.add(result)
    return result


def set_reported_totals(doc: AtifTrajectoriesDocument, totals: dict[str, Any]) -> None:
    """Update run totals without changing steps or leaving manifest copies stale."""
    root = root_entry(doc)
    root_steps = len(root.steps)
    session_steps = sum(len(entry.steps) for entry in doc.trajectories if entry.session_id == root.session_id)

    def updated(metrics: FinalMetrics | None, total_steps: int) -> FinalMetrics:
        return (metrics or FinalMetrics(total_steps=total_steps)).model_copy(update=totals)

    root.trajectory.final_metrics = updated(root.trajectory.final_metrics, root_steps)
    for record in doc.sessions:
        if record.session_id == root.session_id:
            record.session.final_metrics = updated(record.session.final_metrics, session_steps)
    if (manifest := doc.meta.manifest) is not None:
        for record in manifest.sessions:
            if record.session_id == root.session_id:
                record.session.final_metrics = updated(record.session.final_metrics, session_steps)
        for record in manifest.trajectories:
            # The lightweight trajectory preview can omit final metrics.
            if record.trajectory_id == root.trajectory_id and record.trajectory.final_metrics is not None:
                record.trajectory.final_metrics = updated(record.trajectory.final_metrics, root_steps)
    # Reported totals can break the v2 token rules (cache over input), like step counts can.
    keep_tokens_inclusive(doc)


def build_document(
    steps: list[Step],
    *,
    agent: AgentMetadata,
    trajectory_id: str,
    session_id: str | None = None,
    extensions: dict[str, dict[str, Any]] | None = None,
    totals: dict[str, Any] | None = None,
) -> AtifTrajectoriesDocument:
    """
    Wrap one root trajectory's steps in a hydrated ATIF v2 document.

    Hydration fills what is derived from the steps: step counts, final metrics
    (on the trajectory and its session), status and the ``meta.manifest`` preview.
    ``totals`` sets final-metrics fields the steps can't give (e.g. usage reported
    apart from any step); it is applied to every copy of the totals.
    """
    # Fix step counts first so the totals hydration sums are valid too.
    for step in steps:
        _keep_inclusive(step.metrics)
    entry = TrajectoryWithSteps(
        session_id=session_id,
        trajectory_id=trajectory_id,
        trajectory=Trajectory(agent=agent, extensions=extensions or None),
        steps=steps,
    )
    sessions = [SessionRecord(session_id=session_id, session=Session())] if session_id else []
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version=SCHEMA_VERSION, document_type="trajectories"),
        sessions=sessions,
        trajectories=[entry],
    )
    doc = atif.hydrate(doc)
    root = doc.trajectories[0].trajectory
    # Hydration leaves final metrics out when no step reports tokens. Keep the
    # step count anyway, as the v1 adapters did.
    if root.final_metrics is None:
        root.final_metrics = FinalMetrics(total_steps=len(steps))
    if totals:
        set_reported_totals(doc, totals)
    return keep_tokens_inclusive(doc)
