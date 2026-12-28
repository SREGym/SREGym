# HolmesGPT

SREGym client for [HolmesGPT](https://github.com/HolmesGPT/holmesgpt), an open-source SRE agent. It
runs unmodified HolmesGPT inside the standard agent container. The driver talks to the conductor;
HolmesGPT only sees the cluster.

## Running

```bash
export OPENAI_API_KEY="..."
bash docker/agents/build.sh
export SREGYM_AGENT_IMAGE=sregym-agent-base:latest
uv run main.py --problem network_policy_block --agent holmesgpt --model openai/gpt-6-luna
```

The agent image carries the client code. Until a released image includes this client, build the image
as above, and again after a change under `clients/`. Without `SREGYM_AGENT_IMAGE`, a run without
`--force-build` uses the released image. Model names are LiteLLM names, and keys are read from the
provider's usual variable (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ...). For an OpenAI-compatible
endpoint, set `AGENT_API_BASE` and `AGENT_API_KEY` and use an `openai/` model name.

## How a problem runs

1. **Diagnosis.** HolmesGPT gets the application's name, namespaces and description. Its final answer
   is submitted as the diagnosis.
2. **Mitigation.** The same conversation continues with a request to fix the problem. When HolmesGPT
   finishes, the driver submits an empty solution and SREGym checks the cluster.

If HolmesGPT runs out of time in the diagnosis, the driver submits "No diagnosis", which is graded as
a failure, and mitigation starts with a new conversation. If it runs out of time in the mitigation,
the cluster is graded as it was left. If HolmesGPT fails (for example on a provider error), nothing is
submitted and the run is marked failed.

## Differences from `holmes ask`

Every departure from stock HolmesGPT, so a result can be read for what it is:

| | `holmes ask` | This client |
|---|---|---|
| Write commands | Bash commands outside a read-only allow list need a person's approval; `--no-interactive` refuses them | Approved automatically. Mitigation needs them, and the agent container and SREGym's API proxy limit what they can reach |
| How it is called | Command line | `runner.py` calls the same Python functions, because the command line cannot approve writes unattended. These are not a stable API, so the version is pinned in `agents.yaml` |
| System prompt | HolmesGPT's | HolmesGPT's, plus a short note: run unattended, and kubectl may change the cluster (`SYSTEM` in `driver.py`) |
| Toolsets | Defaults | Defaults without `internet`, plus SREGym's Prometheus, Loki and Jaeger MCP servers |
| Model calls | Up to 100 per question | Up to 60 per stage |
| Prompt cache (OpenAI GPT-5.6 and later) | Off: LiteLLM 1.103.10 asks for explicit cache marks and then drops them | On, with OpenAI's automatic marks. This changes the price, not the prompt |

Do not reuse this client's automatic approval on a real cluster.

## Differences from SREGym's stock agents

- HolmesGPT does not call `/submit`. The driver submits, so HolmesGPT cannot submit early or retry.
- The task prompt is this client's own (`DIAGNOSE` and `MITIGATE` in `driver.py`).
- Each stage has its own time limit within `--agent-timeout`.

## Environment variables

Set these in the `holmesgpt` entry's `kickoff_env` in `agents.yaml`.

| Variable | Default | Description |
| --- | --- | --- |
| `HOLMES_MAX_STEPS` | `60` | Model calls per stage. At the limit HolmesGPT must answer without more tools |
| `HOLMES_DIAGNOSIS_SHARE` | `0.6` | Share of the remaining time that diagnosis may use |
| `HOLMES_USE_SREGYM_MCP` | `1` | `0` leaves out SREGym's metrics, logs and traces servers |
| `HOLMES_REQUIRE_CACHE` | `1` | Stop with an error if OpenAI should cache the conversation but nothing was cached after 5 model calls in a stage. `0` runs anyway |
| `HOLMES_CONTEXT_WINDOW` | `128000` | Context window to assume with `AGENT_API_BASE` |

## Artifacts

The driver turns core dumps off. Otherwise a crashing `kubectl` could write its environment, including
the API key, into this directory.

| File | Content |
| --- | --- |
| `holmesgpt_transcript.jsonl` | Every prompt, model call, tool result and submission, written as it happens. SREGym converts it to `trajectory.atif.jsonl` |
| `holmesgpt_results_*.json` | Stage outcomes, token counts and LiteLLM's cost estimate |
| `holmes_diagnosis.json`, `holmes_mitigation.json` | HolmesGPT's conversation at the end of each stage |
