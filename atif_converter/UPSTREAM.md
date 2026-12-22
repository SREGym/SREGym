# Upstream provenance

## ATIF models

The ATIF v1 Pydantic models come from the official `atif` package (`atif.v1`),
published by the Harbor project. They used to be vendored here verbatim from
Harbor commit `fd1a8ea6d411b336c9f377aafae1818fe7b18c8d` (ATIF v1.7).
The SDK adds audio support in v1.8. Direct `atif.v1.Trajectory(...)`
construction defaults to `ATIF-v1.8`.

If you need a v1.7 model, pass `schema_version="ATIF-v1.7"`.

The adapters still create ATIF v1.7 models. SREGym converts these models to
ATIF v2 before it writes `trajectory.atif.jsonl`.

## Ported adapters (`atif_converter/adapters/`)

The per-tool adapters are **clean ports** of Harbor's installed-agent converters
(`src/harbor/agents/installed/`, same upstream commit) into standalone pure
functions with no `harbor` or SREGym dependency. Each adapter accepts the
native agent session file and returns a validated `Trajectory`.

| Adapter | Harbor source | Notes |
| :-- | :-- | :-- |
| `claudecode.py` | `claude_code.py` | session-dir JSONL |
| `codex.py` | `codex.py` | session-dir JSONL; api-call grouping |
| `opencode.py` | `opencode.py` | exported session JSON |
| `copilot.py` | `copilot_cli.py` | `copilot-cli.jsonl`; flat + session-event schemas |
| `gemini.py` | `gemini_cli.py` | archived `sessions/**/session-*.json`; legacy JSON + JSONL |
| `stratus.py` | *(none — bespoke)* | SREGym's own LangGraph agent; see below |

### `stratus.py` is bespoke (no Harbor source)

Stratus is SREGym's own agent, so there is no Harbor converter to port. The
adapter is built from Stratus's emitted trajectory
(`clients/stratus/stratus_agent/driver/driver.py::save_combined_trajectory`):
cumulative LangGraph snapshots (last event per stage = full stage history),
multi-stage (`diagnosis` / `mitigation_attempt_N`) concatenated into one ATIF
trajectory with per-stage boundaries under `extra.stratus.stages`. SREGym's
run converter maps that metadata back to `extra.sregym`. Because it's
our agent, the emitter was extended to serialize `tool_call_id` (id-based tool
matching, with positional fallback for older runs) and `usage_metadata` /
`response_metadata` (per-step token `Metrics`).

### Deliberate deviations from Harbor

- **`copilot.py` emits `ATIF-v1.7`**, not Harbor's hardcoded `ATIF-v1.6` — to
  match the other adapters and the `atif.v1` models (the converter uses
  `ObservationResult.extra`, a v1.7 field).
- **`copilot.py` maps reasoning to first-class `reasoning_content`**: real
  Copilot output carries the turn's reasoning in `assistant.message.data.reasoningText`
  (Harbor leaves it in `extra`) and also emits duplicate standalone
  `assistant.reasoning` events (which we skip). Grounded in `results/0704_2011`.
