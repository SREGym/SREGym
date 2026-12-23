"""Fields to keep while the trace store and viewer still use ATIF v1."""

from typing import Any

from atif.v2 import Action, AgentMetadata, AtifTrajectoriesDocument, FinalMetrics, Step, StepMetrics
from atif.v2.extensions import V1_EXTENSION_NAMESPACE

from atif_converter.adapters._v2 import TOKENS_EXTENSION

# These adapters expose one model call per agent step in v1. Copilot did not
# report per-step counts, and an arbitrary imported v2 adapter can group calls.
_ONE_CALL_PER_AGENT_STEP = {"claudecode", "cloudthinker", "codex", "gemini", "mini-sre", "opencode", "stratus"}

_COMPAT_MODEL = Action | AgentMetadata | FinalMetrics | Step | StepMetrics


def _projection_fields(model: _COMPAT_MODEL, **fields: Any) -> None:
    """Give the SDK's downgrader fields for the v1 projection, not for export."""
    if fields:
        extensions = model.extensions or {}
        model.extensions = {
            **extensions,
            V1_EXTENSION_NAMESPACE: {**fields, **extensions.get(V1_EXTENSION_NAMESPACE, {})},
        }


def _reported_breakdown(
    agent: str, reasoning: int | None, cache_write: int | None, *, total: bool = False
) -> dict[str, int]:
    values: dict[str, int] = {}
    if reasoning is not None:
        values["reasoning_tokens"] = reasoning
        if agent in {"codex", "mini-sre"}:
            values["reasoning_output_tokens"] = reasoning
        elif agent == "gemini" and not total:
            values["thoughts_tokens"] = reasoning
    if cache_write is not None:
        values["cache_write_tokens"] = cache_write
        if agent in {"claudecode", "mini-sre"}:
            key = (
                "total_cache_creation_input_tokens"
                if agent == "claudecode" and total
                else "cache_creation_input_tokens"
            )
            values[key] = cache_write
    return values


def _project_metrics_extra(metrics: StepMetrics | FinalMetrics, extra: dict[str, Any]) -> None:
    """Expose withheld values as diagnostics, not as v1 token or cost fields."""
    extensions = metrics.extensions or {}
    withheld = extensions.get(TOKENS_EXTENSION)
    if not extra and not withheld:
        return
    projection = extensions.get(V1_EXTENSION_NAMESPACE) or {}
    if isinstance(previous := projection.get("extra"), dict):
        extra = {**extra, **previous}
    if withheld:
        extra = {**extra, TOKENS_EXTENSION: withheld}
    metrics.extensions = {**extensions, V1_EXTENSION_NAMESPACE: {**projection, "extra": extra}}


def preserve_native_fields(doc: AtifTrajectoriesDocument) -> None:
    """Add compatibility fields to the in-memory document just before downgrade."""
    for entry in doc.trajectories:
        trajectory = entry.trajectory
        if V1_EXTENSION_NAMESPACE in (trajectory.extensions or {}):
            # Migrated v1 files already carry the original values.
            continue
        agent = trajectory.agent
        if agent is None or agent.name is None:
            continue
        name = agent.name
        namespace = f"org.sregym.{name.replace('-', '_')}"
        agent_extra = (agent.extensions or {}).get(namespace)
        if agent_extra:
            _projection_fields(agent, extra=agent_extra)

        final = trajectory.final_metrics
        if final is not None:
            extra: dict[str, Any] = _reported_breakdown(
                name, final.total_reasoning_tokens, final.total_cache_write_tokens, total=True
            )
            if name in _ONE_CALL_PER_AGENT_STEP - {"cloudthinker"} or name == "copilot":
                extra["token_metrics_version"] = 2
            if name == "copilot" and (result := (trajectory.extensions or {}).get(namespace, {}).get("result")):
                extra["copilot_result"] = result
            if (
                name == "opencode"
                and (uncached := (final.extensions or {}).get(namespace, {}).get("uncached_input_tokens")) is not None
            ):
                extra["input_tokens"] = uncached
            _project_metrics_extra(final, extra)

        for step in entry.steps:
            step_fields: dict[str, Any] = {}
            step_extra = (step.extensions or {}).get(namespace)
            if step_extra:
                step_fields["extra"] = step_extra
            if step.source == "agent" and name in _ONE_CALL_PER_AGENT_STEP:
                step_fields["llm_call_count"] = 1
            _projection_fields(step, **step_fields)

            if (metrics := step.metrics) is not None:
                extra = _reported_breakdown(name, metrics.reasoning_tokens, metrics.cache_write_tokens)
                if name == "gemini" and step_extra and "tool_tokens" in step_extra:
                    extra["tool_tokens"] = step_extra["tool_tokens"]
                _project_metrics_extra(metrics, extra)
            for action in step.actions:
                result_extra = (action.extensions or {}).get(namespace)
                if result_extra:
                    if name == "copilot":
                        result_extra = result_extra.get("result", result_extra)
                    _projection_fields(action, observation_extra=result_extra)
