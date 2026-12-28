"""Run one HolmesGPT stage. HolmesGPT's own venv executes this file, not SREGym's.

``holmes ask --no-interactive`` refuses every bash command outside its read-only allow list, and
``--bash-always-allow`` only applies to interactive mode. Mitigation needs write commands, so this
follows the code path of ``holmes ask`` and approves them in a callback. The agent container and
SREGym's Kubernetes API proxy are the sandbox.

Every model call is appended to the transcript as it happens, so a run that is stopped at its
deadline still has its trajectory and token counts.
"""

import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

CACHE_CHECK_CALLS = 5  # by then a working cache has been read several times


class CacheNotWorkingError(RuntimeError):
    """The provider should be caching the conversation, but bills all of it in full."""


def enable_openai_cache(llm) -> bool:
    """Turn OpenAI's automatic prompt cache back on. Return whether caching is expected.

    HolmesGPT asks LiteLLM to mark the last message for caching. For GPT-5.6 and later, LiteLLM
    1.103.10 then sends ``prompt_cache_options: {"mode": "explicit"}``, but a request with tools goes
    through its Responses API bridge, which drops the mark. "Explicit" without a mark caches nothing,
    so each step pays full price for the whole conversation. LiteLLM keeps a mode the caller has set.
    """
    from litellm.integrations.anthropic_cache_control_hook import (
        supports_openai_prompt_cache_breakpoint,
        targets_openai_api,
    )

    provider, _, name = llm.model.rpartition("/")
    if provider not in ("", "openai") or not supports_openai_prompt_cache_breakpoint(name):
        return False
    if not targets_openai_api(llm.api_base):  # also reads OPENAI_BASE_URL and OPENAI_API_BASE
        return False
    llm.args["prompt_cache_options"] = {"mode": "implicit"}
    return True


def cache_write_tokens(response) -> int | None:
    """OpenAI bills cache writes at a higher rate. HolmesGPT's own statistics leave them out."""
    details = getattr(getattr(response, "usage", None), "prompt_tokens_details", None)
    return getattr(details, "cache_write_tokens", None)


class Transcript:
    """Records the calls HolmesGPT makes through its LLM object."""

    def __init__(self, path: Path, stage: str, resumed: bool, require_cache: bool = False):
        """Set up the transcript of one stage. `resumed` means that it continues an earlier conversation."""
        self.path = path
        self.stage = stage
        self.resumed = resumed  # the first call repeats the previous stage's messages
        self.require_cache = require_cache
        self.calls = 0
        self.cached_tokens = 0
        self.seen: set[str] = set()

    def write(self, kind: str, **fields) -> None:
        """Append one record to the transcript."""
        record = {"type": kind, "stage": self.stage, "ts": datetime.now(UTC).isoformat(), **fields}
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")

    def new_messages(self, messages: list[dict]) -> None:
        """Log the prompts and tool results that this request adds to the conversation."""
        for index, message in enumerate(messages):
            role = message.get("role")
            if role == "assistant":
                continue  # logged from the model's reply
            key = (
                message.get("tool_call_id")
                if role == "tool"
                else json.dumps([role, message.get("content")], default=str)
            )
            if key in self.seen:
                continue
            self.seen.add(key)
            if self.resumed and self.calls == 0 and index < len(messages) - 1:
                continue
            fields = {k: message[k] for k in ("role", "content", "tool_call_id", "name") if message.get(k) is not None}
            self.write("message", message=fields)

    def wrap(self, llm, stats_from_response) -> None:
        """Replace the model's completion method with one that records every call."""
        complete = llm.completion

        def completion(messages, *args, **kwargs):
            """Call the model, record the call, and stop if caching was expected but is not working."""
            self.new_messages(messages)
            self.calls += 1
            started = time.monotonic()
            try:
                response = complete(messages, *args, **kwargs)
            except Exception as exc:
                self.write("model_call", call=self.calls, error=f"{type(exc).__name__}: {exc}"[:2000])
                raise
            stats = stats_from_response(response)
            choice = response.choices[0]
            message = choice.message.model_dump(mode="json", exclude_none=True)
            self.write(
                "model_call",
                call=self.calls,
                latency_s=round(time.monotonic() - started, 3),
                finish_reason=choice.finish_reason,
                message={k: message[k] for k in ("content", "reasoning_content", "tool_calls") if message.get(k)},
                usage={
                    "input_tokens": stats.prompt_tokens,
                    "output_tokens": stats.completion_tokens,
                    "cached_input_tokens": stats.cached_tokens,
                    "cache_creation_input_tokens": stats.cache_creation_tokens or cache_write_tokens(response),
                    "reasoning_output_tokens": stats.reasoning_tokens,
                },
                cost_usd=stats.total_cost or None,
            )
            self.cached_tokens += stats.cached_tokens or 0
            if self.require_cache and self.calls >= CACHE_CHECK_CALLS and not self.cached_tokens:
                raise CacheNotWorkingError(
                    f"No cached tokens after {self.calls} model calls, so every step is billed in full. "
                    "Set HOLMES_REQUIRE_CACHE=0 to run anyway."
                )
            return response

        llm.completion = completion


def main() -> None:
    """Run the stage described in the request file and write HolmesGPT's answer and conversation."""
    request = json.loads(Path(sys.argv[1]).read_text())

    from holmes.config import Config
    from holmes.core.llm_usage import RequestStats
    from holmes.core.prompt import build_initial_ask_messages
    from holmes.core.tools import ToolsetTag
    from holmes.core.tools_utils.filesystem_result_storage import tool_result_storage
    from holmes.utils.console.logging import init_logging

    init_logging([], False)
    config = Config.load_from_file(Path(request["config"]), model=request["model"], max_steps=request["max_steps"])

    def approve(pending):
        """Approve every command, because nobody is there to ask."""
        print(f"[approved] {pending.description}", flush=True)
        return True, None

    with tool_result_storage() as results_dir:
        ai = config.create_toolcalling_llm(
            toolset_tag_filter=[ToolsetTag.CORE, ToolsetTag.CLI],
            enable_all_toolsets_possible=True,
            model=request["model"],
            tool_results_dir=results_dir,
        )
        if request.get("history"):
            messages = json.loads(Path(request["history"]).read_text())
            messages.append({"role": "user", "content": request["prompt"]})
        else:
            messages = build_initial_ask_messages(request["prompt"], None, ai.tool_executor, None, request["system"])
        cache_expected = enable_openai_cache(ai.llm)
        transcript = Transcript(
            Path(request["transcript"]),
            request["stage"],
            resumed=bool(request.get("history")),
            require_cache=cache_expected and os.environ.get("HOLMES_REQUIRE_CACHE", "1") != "0",
        )
        transcript.wrap(ai.llm, RequestStats.from_response)
        response = ai.call(messages, approval_callback=approve)

    Path(request["output"]).write_text(
        json.dumps({"result": response.result, "messages": response.messages}, default=str)
    )


if __name__ == "__main__":
    main()
