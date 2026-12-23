# Upstream provenance

## ATIF SDK

The converter uses the official `atif` package. Claude Code and Codex use
the SDK's adapters. The other adapters use `atif.v2` models directly.

The trace store and viewer still read a v1 projection. Direct construction
with `atif.v1.Trajectory(...)` defaults to ATIF v1.8.
To construct a v1.7 trajectory, pass `schema_version="ATIF-v1.7"`.

## Adapter sources

The Copilot, Gemini, and OpenCode adapters began as ports from
`src/harbor/agents/installed/` at Harbor commit
`fd1a8ea6d411b336c9f377aafae1818fe7b18c8d`. They do not import Harbor or
SREGym.

| Adapter | Source |
| :-- | :-- |
| `claudecode.py` | ATIF SDK, format `claude-code` |
| `codex.py` | ATIF SDK, format `codex` |
| `opencode.py` | Harbor's `opencode.py` |
| `copilot.py` | Harbor's `copilot_cli.py` |
| `gemini.py` | Harbor's `gemini_cli.py` |
| `cloudthinker.py`, `mini_sre.py`, `stratus.py` | SREGym adapters |

Stratus writes cumulative LangGraph snapshots. The adapter reads the last
snapshot for each stage and combines the stages into one trajectory.
The standalone adapter stores stage boundaries in the `org.sregym.stratus`
extension. The SREGym run converter moves them to `org.sregym`.

Stratus matches tool results by `tool_call_id`. If an older log does not
have IDs, the adapter matches results by position.
The adapter reads token counts from `usage_metadata` and `response_metadata`.

Copilot uses `assistant.message.data.reasoningText` for ATIF reasoning
content. The adapter skips duplicate `assistant.reasoning` events.
