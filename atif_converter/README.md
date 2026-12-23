# Standalone ATIF converter

This folder converts native coding-agent session files to validated Agent
Trajectory Interchange Format (ATIF) v1.7 `Trajectory` objects. You can copy
this folder into another project without the rest of SREGym.
The converter requires Python 3.12 or later.

In the Python environment for your project, install the ATIF SDK:

```sh
python -m pip install "atif[pydantic]==2.0.0"
```

```python
from atif_converter import convert

trajectory = convert("path/to/session.jsonl")
payload = trajectory.to_json_dict()
```

The converter detects the agent from the file contents. An explicit override
is available when the source is already known:

```python
trajectory = convert("path/to/session.jsonl", agent="codex")
```

## Inputs

| Agent | File to pass |
| --- | --- |
| Claude Code | The primary project session `.jsonl` file under Claude's `projects/` session directory |
| Codex | The rollout/session `.jsonl` file under `$CODEX_HOME/sessions/` |
| Copilot CLI | The structured `copilot-cli.jsonl` produced with `--output-format json` |
| Gemini CLI | A native `session-*.json` or newer `session-*.jsonl` file |
| mini-sre | The `mini_sre_transcript.jsonl` in the run's log folder, with the `steps/` folder beside it for reasoning |
| OpenCode | The `session-*.json` produced by `opencode export` |
| Stratus | The combined `*_stratus_agent_trajectory.jsonl` file |

Supported explicit agent names are `claudecode`, `codex`, `copilot`, `gemini`,
`mini-sre`, `opencode`, and `stratus`.

Missing paths raise `FileNotFoundError`. Unknown formats and failed conversions
raise subclasses of `AtifConverterError`.

Some Copilot versions omit input and cache counts from the CLI stream.
The converter accepts optional native OpenTelemetry JSONL files from the same run:

```python
trajectory = convert("copilot-cli.jsonl", telemetry_files=["copilot-otel.jsonl"])
```

Telemetry supplies final token counts without adding them to the CLI totals.
The converter ignores duplicate spans and aggregate parent spans.
CLI counts remain available for fields that telemetry does not report.
Without telemetry, conversion works as before. Other agents do not accept this argument.

## Token metrics

Prompt totals include cache reads and writes. Completion totals include
reasoning. Cached tokens are a subset of prompt tokens, not additional tokens.
Reasoning and cache-write counts remain in `extra` when the source reports them.
Unknown counts remain unset; a reported zero remains zero.

New conversions set `final_metrics.extra.token_metrics_version` to `2`.
Earlier conversions did not use consistent token definitions. Existing files
remain unchanged until the caller converts their source recordings again.

Adapters normalize the source counts inside this package. They do not import
SREGym clients or use SREGym result files to calculate token totals.

## Scope

This is an importable source folder, not a separately published distribution.
SREGym keeps its run-directory discovery, metadata enrichment, post-processing,
and SQLite storage outside this folder. The ATIF models come from the `atif` package
(`atif.v1`). Adapter provenance and deviations are recorded in `UPSTREAM.md`.

## ATIF v2 output

SREGym writes `<run_dir>/trajectory.atif.jsonl` with the official
[`atif`](https://pypi.org/project/atif/) package. Each line contains one JSON
record. The adapters in this folder still build an ATIF v1.7 trajectory.
SREGym converts that trajectory to v2 before it writes the file.
If the per-attempt result gives an outcome, SREGym sets the trajectory status.

The trace store and viewer read `trajectory.atif.jsonl`. They do not read older
`trajectory.json` files directly.

### Convert an older trajectory

From the SREGym checkout, replace `path/to/run_1` with the path to the run.
Then run this command:

```sh
uv run atif migrate path/to/run_1/trajectory.json --to v2 -o path/to/run_1/trajectory.atif.jsonl
```

The command keeps the original file. It does not need the raw agent logs.
