# Standalone ATIF converter

This converter reads coding-agent session files and returns an
`AtifTrajectoriesDocument` in Agent Trajectory Interchange Format (ATIF) v2.
The converter requires Python 3.12 or later and does not import SREGym.

## Convert a session

Copy this folder into your project.
Install the ATIF SDK in the Python environment for that project:

```sh
python -m pip install "atif[pydantic]==2.0.0"
```

```python
import atif

from atif_converter import convert

document = convert("path/to/session.jsonl")
atif.dump(document, "trajectory.atif.jsonl")
```

The converter detects the agent from the file contents. An explicit override
is available when the source is already known:

```python
document = convert("path/to/session.jsonl", agent="codex")
```

## Inputs

| Agent | File to pass |
| --- | --- |
| Claude Code | The primary project session `.jsonl` file under Claude's `projects/` session directory |
| CloudThinker | The `cloudthinker_session.json` file in the run directory |
| Codex | The rollout/session `.jsonl` file under `$CODEX_HOME/sessions/` |
| Copilot CLI | The structured `copilot-cli.jsonl` produced with `--output-format json` |
| Gemini CLI | A native `session-*.json` or newer `session-*.jsonl` file |
| HolmesGPT | The `holmesgpt_transcript.jsonl` in the run's log folder |
| mini-sre | The `mini_sre_transcript.jsonl` in the run's log folder, with the `steps/` folder beside it for reasoning |
| OpenCode | The `session-*.json` produced by `opencode export` |
| Stratus | The combined `*_stratus_agent_trajectory.jsonl` file |

Supported explicit agent names are `claudecode`, `cloudthinker`, `codex`,
`copilot`, `gemini`, `holmesgpt`, `mini-sre`, `opencode`, and `stratus`.

Missing paths raise `FileNotFoundError`. Unknown formats and failed conversions
raise subclasses of `AtifConverterError`.

Some Copilot versions omit input and cache counts from the CLI stream.
The converter accepts optional native OpenTelemetry JSONL files from the same run:

```python
document = convert("copilot-cli.jsonl", telemetry_files=["copilot-otel.jsonl"])
```

Telemetry supplies final token counts without adding them to the CLI totals.
The converter ignores duplicate spans and aggregate parent spans.
CLI counts remain available for fields that telemetry does not report.
Without telemetry, conversion works as before. Other agents do not accept this argument.

## Token metrics

Prompt totals include cache reads and writes. Completion totals include
reasoning. Cached tokens are a subset of prompt tokens, not additional tokens.
ATIF v2 has separate fields for reasoning and cache-write counts.
The converter leaves unknown counts unset and keeps reported zeros.

Adapters normalize the source counts inside this package. They do not import
SREGym clients or use SREGym result files to calculate token totals.

## Scope

This is an importable source folder, not a separately published distribution.
SREGym keeps its run-directory discovery, metadata enrichment, post-processing,
and SQLite storage outside this folder. See `UPSTREAM.md` for the sources of
the adapters.

## ATIF v2 output

SREGym writes `<run_dir>/trajectory.atif.jsonl` with the ATIF SDK.
The adapters produce v2 documents directly. Each line contains one JSON record.
If the per-attempt result gives an outcome, SREGym sets the trajectory status.

The trace store and viewer read `trajectory.atif.jsonl`. They do not read older
`trajectory.json` files directly.

### Convert an older trajectory

In this command, replace `path/to/run_1` with the run directory.
Run the command from the SREGym checkout:

```sh
uv run atif migrate path/to/run_1/trajectory.json --to v2 -o path/to/run_1/trajectory.atif.jsonl
```

The command keeps the original file. It does not need the raw agent logs.

### Rebuild an older trace index

The trace store does not update an older `results/traces.db` in place. Once
active runs have finished, move that database aside as a backup. Convert any
remaining v1 trajectories you want to include, then rebuild the index from the
v2 files:

```sh
uv run python -m sregym.traces.store ingest results/
```
