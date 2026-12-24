from unittest.mock import Mock

import pytest

from sregym.service.container_runner import ContainerConfig, ContainerRunner
from sregym.service.internet_policy import InternetPolicy
from sregym.service.provider_endpoints import is_provider_variable

# Forwarded to every agent: run settings, and the endpoint configured for the agent itself.
SHARED_VARS = {
    "AGENT_MODEL_ID",
    "AGENT_REASONING_EFFORT",
    "AGENT_API_BASE",
    "AGENT_API_KEY",
    "API_HOSTNAME",
    "API_PORT",
    "MCP_SERVER_PORT",
    "MCP_SERVER_URL",
    "EXPOSE_SERVER",
    "SESSION_CACHE_SIZE",
    "SESSION_TTL",
    "LLM_QUERY_MAX_RETRIES",
    "LLM_QUERY_INIT_RETRY_DELAY",
    "WAIT_FOR_POD_READY_TIMEOUT",
}


@pytest.fixture
def host(monkeypatch, tmp_path):
    """A host with every provider variable set, no AGENT_* endpoint, and a ~/.aws directory."""
    for name in ContainerRunner.API_KEY_VARS:
        if name in SHARED_VARS:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, "secret")
    (tmp_path / ".aws").mkdir()
    monkeypatch.setattr("sregym.service.container_runner.Path.home", lambda: tmp_path)
    return monkeypatch


def make_runner(agent, model, **env_vars):
    policy = InternetPolicy.from_mode("open", agent_name=agent, model_id=model)
    return ContainerRunner(ContainerConfig(env_vars={"AGENT_MODEL_ID": model, **env_vars}, internet_policy=policy))


def provider_vars(env):
    return {name for name in env if name in ContainerRunner.API_KEY_VARS and name not in SHARED_VARS}


def mounts_aws(runner, extra_env=None):
    return any("/root/.aws" in arg for arg in runner._build_base_docker_args(extra_env))


def test_every_forwardable_variable_has_an_owner():
    # A variable no provider owns goes to every agent, so a new provider key must match a prefix.
    assert {name for name in ContainerRunner.API_KEY_VARS if not is_provider_variable(name)} == SHARED_VARS


@pytest.mark.parametrize(
    ("agent", "model", "prefixes"),
    [
        ("claudecode", "claude-opus-5-5", ("ANTHROPIC_", "CLAUDE_CODE_")),
        ("claudecode_radar", "anthropic/claude-opus-5-5", ("ANTHROPIC_", "CLAUDE_CODE_")),
        ("claudecode", "bedrock/us.anthropic.claude-sonnet-5", ("AWS_",)),
        ("codex", "gpt-5", ("OPENAI_",)),
        ("codex", "bedrock/us.openai.gpt-5.5", ("AWS_",)),
        ("copilot", "gpt-4.1", ("COPILOT_", "GITHUB_")),
        ("cursor", "auto", ("CURSOR_",)),
        ("gemini", "gemini-2.5-pro", ("GEMINI_", "GOOGLE_", "VERTEX")),
        ("autosubmit", "bedrock/us.anthropic.claude-sonnet-5", ()),
        ("debug", "gpt-5", ()),
        ("cursor", "bedrock/us.anthropic.claude-sonnet-5", ("CURSOR_",)),
        ("Codex", "glm-5.3-flash", ("OPENAI_",)),
        ("cursor", "custom_openai/model", ("CURSOR_",)),
        ("gemini", "my-tuned-model", ("GEMINI_", "GOOGLE_", "VERTEX")),
        ("claudecode", "glm-5.3-flash", ("ANTHROPIC_", "CLAUDE_CODE_")),
        ("stratus", "gpt-5", ("OPENAI_",)),
        ("stratus", "anthropic/claude-sonnet-4-6", ("ANTHROPIC_",)),
        ("stratus", "chatgpt-4o-latest", ("OPENAI_",)),
        ("stratus", "codex-mini-latest", ("OPENAI_",)),
        ("stratus", "custom_openai/model", ("OPENAI_",)),
        ("stratus", "azure/gpt-4o", ("AZURE_",)),
        ("stratus", "groq/model", ("GROQ_",)),
        ("stratus", "mistral/model", ("MISTRAL_",)),
        ("stratus", "moonshot/model", ("MOONSHOT_",)),
        ("stratus", "openrouter/anthropic/claude-opus-5-5", ("OPENROUTER_",)),
        ("stratus", "huggingface/model", ("HF_",)),
        ("stratus", "meta_llama/Llama-4", ("LLAMA_",)),
        ("stratus", "watsonx/model", ("WATSONX_", "WX_", "WML_")),
        ("stratus", "zai/glm-5", ("ZAI_", "GLM_", "ZHIPU_")),
        ("stratus", "vertex_ai/gemini-2.5-pro", ("GEMINI_", "GOOGLE_", "VERTEX")),
        ("stratus", "sagemaker/jumpstart-model", ("AWS_",)),
        ("stratus", "sagemaker_chat/model", ("AWS_",)),
        ("stratus", "ollama_chat/qwen3-coder:30b", ()),
        ("mini-sre", "deepseek/deepseek-flash", ("DEEPSEEK_",)),
        ("opencode", "google/gemini-2.5-pro", ("GEMINI_", "GOOGLE_", "VERTEX")),
        ("opencode", "github-copilot/gpt-5", ("COPILOT_", "GITHUB_")),
        ("opencode", "local/qwen3-coder", ()),
        ("my-own-agent", "xai/grok-4", ("XAI_",)),
    ],
)
def test_agent_receives_only_its_own_provider_variables(host, agent, model, prefixes):
    env = make_runner(agent, model)._build_env_vars()

    expected = {name for name in ContainerRunner.API_KEY_VARS if name.startswith(prefixes)} if prefixes else set()
    assert provider_vars(env) == expected


@pytest.mark.parametrize(
    ("agent", "model"),
    [
        ("codex", "glm-5.3-flash"),
        ("stratus", "openai/local-model"),
        ("stratus", "anthropic/claude-opus-5-5"),
        ("mini-sre", "openai/local-model"),
    ],
)
def test_custom_endpoint_key_replaces_the_vendor_key(host, agent, model):
    host.setenv("AGENT_API_BASE", "https://models.example.test/v1")
    host.setenv("AGENT_API_KEY", "agent-key")

    env = make_runner(agent, model)._build_env_vars()

    assert env["AGENT_API_KEY"] == "agent-key"
    assert provider_vars(env) == set()


def test_custom_endpoint_keeps_azure_settings(host):
    # An azure/ model needs AZURE_API_VERSION even when the endpoint and key are the agent's own.
    host.setenv("AGENT_API_BASE", "https://azure.example.test")
    host.setenv("AGENT_API_KEY", "agent-key")

    assert make_runner("stratus", "azure/gpt-4o")._build_env_vars()["AZURE_API_VERSION"] == "secret"


@pytest.mark.parametrize(
    ("base", "key"), [("https://proxy.example.test/v1", ""), ("", "agent-key"), (" ", "agent-key")]
)
def test_incomplete_custom_endpoint_keeps_the_openai_key(host, base, key):
    # LiteLLM and Codex fall back to OPENAI_API_KEY unless the agent has both an endpoint and a key.
    host.setenv("AGENT_API_BASE", base)
    host.setenv("AGENT_API_KEY", key)

    assert make_runner("stratus", "openai/gpt-5")._build_env_vars()["OPENAI_API_KEY"] == "secret"


def test_opencode_keeps_the_openai_key_with_an_agent_endpoint_set(host):
    # OpenCode reads AGENT_API_BASE and AGENT_API_KEY for local/ models only.
    host.setenv("AGENT_API_BASE", "https://models.example.test/v1")
    host.setenv("AGENT_API_KEY", "agent-key")

    assert make_runner("opencode", "openai/gpt-5")._build_env_vars()["OPENAI_API_KEY"] == "secret"


@pytest.mark.parametrize(("key", "warns"), [("", True), ("agent-key", False)])
def test_unknown_provider_receives_no_credentials(host, key, warns):
    warning = Mock()
    host.setattr("sregym.service.container_runner.logger.warning", warning)
    host.setenv("AGENT_API_BASE", "https://models.example.test/v1")
    host.setenv("AGENT_API_KEY", key)

    assert provider_vars(make_runner("stratus", "unknown/model")._build_env_vars()) == set()
    assert warning.called is warns


@pytest.mark.parametrize(("agent", "model"), [("codex", None), (None, "gpt-5")])
def test_agent_or_model_alone_is_enough_to_narrow(host, agent, model):
    policy = InternetPolicy.from_mode("open", agent_name=agent, model_id=model)

    env = ContainerRunner(ContainerConfig(internet_policy=policy))._build_env_vars()

    assert provider_vars(env) == {"OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_BASE_URL"}


def test_kickoff_env_model_selects_the_provider(host):
    runner = make_runner("stratus", "gpt-5")
    kickoff_env = {"AGENT_MODEL_ID": "bedrock/us.anthropic.claude-sonnet-5"}

    assert {name.split("_")[0] for name in provider_vars(runner._build_env_vars(kickoff_env))} == {"AWS"}
    assert mounts_aws(runner, kickoff_env)


def test_kickoff_env_can_pass_another_provider_key(host):
    env = make_runner("claudecode", "claude-opus-5-5")._build_env_vars({"GITHUB_TOKEN": "chosen"})

    assert env["GITHUB_TOKEN"] == "chosen"
    assert "OPENAI_API_KEY" not in env


def test_aws_dir_is_mounted_only_for_agents_that_use_aws(host):
    assert not mounts_aws(make_runner("codex", "gpt-5"))
    assert not mounts_aws(make_runner("autosubmit", "bedrock/us.anthropic.claude-sonnet-5"))
    assert mounts_aws(make_runner("codex", "gpt-5", AWS_PROFILE="chosen"))
    assert mounts_aws(make_runner("codex", "gpt-5"), {"AWS_PROFILE": "chosen"})
    assert mounts_aws(make_runner("stratus", "bedrock/us.anthropic.claude-sonnet-5"))


def test_host_aws_chain_is_not_resolved_for_an_agent_without_a_model(host):
    host.delenv("AWS_ACCESS_KEY_ID")
    host.setattr(
        "sregym.service.container_runner._host_aws_credentials", lambda: pytest.fail("resolved AWS credentials")
    )

    make_runner("autosubmit", "bedrock/us.anthropic.claude-sonnet-5")._build_env_vars()
