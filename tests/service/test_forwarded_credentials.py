import os
from unittest.mock import Mock

import pytest

from sregym.service.container_runner import ContainerConfig, ContainerRunner
from sregym.service.internet_policy import EndpointRule, InternetPolicy
from sregym.service.provider_endpoints import is_provider_variable

# Non-provider variables. The agent endpoint is only sent to drivers that use it.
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
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "eval"))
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
    assert set(ContainerRunner.RUN_VARS) == SHARED_VARS - {"AGENT_API_BASE", "AGENT_API_KEY"}
    assert {name for name in ContainerRunner.API_KEY_VARS if not is_provider_variable(name)} == SHARED_VARS


@pytest.mark.parametrize(
    ("agent", "model", "prefixes"),
    [
        ("claudecode", "bedrock/us.anthropic.claude-sonnet-5", ("AWS_",)),
        ("codex", "gpt-5", ("OPENAI_",)),
        ("codex", "bedrock/us.openai.gpt-5.5", ("AWS_",)),
        ("copilot", "gpt-4.1", ("COPILOT_PROVIDER_",)),
        ("cursor", "auto", ("CURSOR_",)),
        ("gemini", "gemini-2.5-pro", ("GEMINI_API_", "GOOGLE_GEMINI_BASE_URL")),
        ("autosubmit", "bedrock/us.anthropic.claude-sonnet-5", ()),
        ("debug", "gpt-5", ()),
        ("cursor", "bedrock/us.anthropic.claude-sonnet-5", ("CURSOR_",)),
        ("Codex", "glm-5.3-flash", ("OPENAI_",)),
        ("cursor", "custom_openai/model", ("CURSOR_",)),
        ("gemini", "my-tuned-model", ("GEMINI_API_", "GOOGLE_GEMINI_BASE_URL")),
        ("claudecode", "glm-5.3-flash", ("ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_")),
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
        ("stratus", "huggingface/model", ("HF_", "HUGGINGFACE_")),
        ("stratus", "meta_llama/Llama-4", ("LLAMA_",)),
        ("stratus", "watsonx/model", ("WATSONX_", "WX_", "WML_")),
        ("stratus", "zai/glm-5", ("ZAI_", "GLM_", "ZHIPU_")),
        ("stratus", "vertex_ai/gemini-2.5-pro", ("GEMINI_", "GOOGLE_", "VERTEX")),
        ("stratus", "sagemaker/jumpstart-model", ("AWS_",)),
        ("stratus", "sagemaker_chat/model", ("AWS_",)),
        ("stratus", "ollama_chat/qwen3-coder:30b", ()),
        ("mini-sre", "deepseek/deepseek-flash", ("DEEPSEEK_",)),
        ("holmesgpt", "openai/gpt-6.1-terra", ("OPENAI_",)),
        ("holmesgpt", "gpt-6.1-terra", ("OPENAI_",)),
        (
            "opencode",
            "google/gemini-2.5-pro",
            (
                "GEMINI_API_KEY",
                "GOOGLE_GENERATIVE_AI_API_KEY",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "GOOGLE_CLOUD_",
                "GOOGLE_GENAI_USE_VERTEXAI",
                "GOOGLE_API_KEY",
            ),
        ),
        ("opencode", "github-copilot/gpt-5", ("GITHUB_",)),
        ("opencode", "local/qwen3-coder", ()),
        ("my-own-agent", "xai/grok-4", ("XAI_",)),
    ],
)
def test_agent_receives_only_its_own_provider_variables(host, agent, model, prefixes):
    if agent.casefold() == "codex":
        # Test native API-key auth here; URL + key uses a Responses provider.
        host.delenv("OPENAI_API_BASE")
        host.delenv("OPENAI_BASE_URL")
    env = make_runner(agent, model)._build_env_vars()

    expected = {name for name in ContainerRunner.API_KEY_VARS if name.startswith(prefixes) and name in os.environ}
    assert provider_vars(env) == expected


@pytest.mark.parametrize(
    ("agent", "model"),
    [
        ("codex", "glm-5.3-flash"),
        ("stratus", "openai/local-model"),
        ("stratus", "anthropic/claude-opus-5-5"),
        ("mini-sre", "openai/local-model"),
        ("stratus", "openrouter/third-party/unknown"),
        ("mini-sre", "groq/unknown"),
        ("mini-sre", "lab/experimental-v42"),
        ("opencode", "local/lab/experimental-v42"),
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

    env = make_runner("stratus", "azure/gpt-4o")._build_env_vars()
    assert provider_vars(env) == {"AZURE_API_VERSION"}


def test_dedicated_key_without_custom_base_keeps_provider_routing_not_second_key(host):
    host.setenv("AGENT_API_KEY", "dedicated")
    host.setenv("OPENAI_API_BASE", "https://lab.example/v1")
    env = make_runner("stratus", "openai/lab/experimental-v42")._build_env_vars()
    assert env["OPENAI_API_BASE"] == "https://lab.example/v1"
    assert env["AGENT_API_KEY"] == "dedicated"
    assert "OPENAI_API_KEY" not in env


def test_custom_hosted_model_keeps_only_the_explicit_destination_and_credentials(host):
    policy = InternetPolicy.from_mode("filtered", agent_name="mini-sre", model_id="openai/lab/experimental-v42")
    runner = ContainerRunner(ContainerConfig(internet_policy=policy))
    env = runner._build_env_vars({"AGENT_API_BASE": "https://lab.example:8443/tenant/v1", "AGENT_API_KEY": "dedicated"})
    destinations = {r for r in runner._configured_egress_rules(env) if r.host != "host.docker.internal"}
    assert destinations == {EndpointRule("lab.example", 8443)}
    assert env["AGENT_API_KEY"] == "dedicated"
    assert not provider_vars(env)


def test_agent_override_can_mask_a_host_endpoint(host):
    host.setenv("AGENT_API_BASE", "https://lab.example/v1")
    host.setenv("AGENT_API_KEY", "dedicated")
    env = make_runner("stratus", "openai/gpt-5")._build_env_vars({"AGENT_API_BASE": "", "AGENT_API_KEY": ""})
    assert env["OPENAI_API_KEY"] == "secret"
    assert not env["AGENT_API_BASE"] and not env["AGENT_API_KEY"]


@pytest.mark.parametrize("model", ["openai/gpt-5", "ollama_chat/qwen", "anthropic/claude", "custom_openai/lab"])
def test_keyless_custom_base_never_borrows_host_credentials(host, model):
    host.setenv("AGENT_API_BASE", "https://proxy.example.test/v1")
    env = make_runner("stratus", model)._build_env_vars()
    assert "AGENT_API_KEY" not in env
    assert not provider_vars(env)


def test_opencode_keeps_the_openai_key_with_an_agent_endpoint_set(host):
    # OpenCode reads AGENT_API_BASE and AGENT_API_KEY for local/ models only.
    host.setenv("AGENT_API_BASE", "https://models.example.test/v1")
    host.setenv("AGENT_API_KEY", "agent-key")

    assert make_runner("opencode", "openai/gpt-5")._build_env_vars()["OPENAI_API_KEY"] == "secret"


def test_unknown_provider_receives_no_credentials(host):
    warning = Mock()
    host.setattr("sregym.service.container_runner.logger.warning", warning)
    assert provider_vars(make_runner("stratus", "unknown/model")._build_env_vars()) == set()
    assert warning.called


@pytest.mark.parametrize("agent", ["claudecode", "claudecode_radar"])
def test_claude_auth_follows_driver_precedence(host, agent):
    runner = make_runner(agent, "claude-opus")
    env = runner._build_env_vars()
    assert "CLAUDE_CODE_OAUTH_TOKEN" in env
    assert "ANTHROPIC_API_KEY" not in env
    assert runner._build_env_vars({"CLAUDE_CODE_OAUTH_TOKEN": ""})["ANTHROPIC_API_KEY"] == "secret"


def test_copilot_auth_uses_only_one_token(host):
    runner = make_runner("copilot", "gpt-5")
    host.delenv("COPILOT_PROVIDER_BASE_URL")
    assert provider_vars(runner._build_env_vars()) == {"COPILOT_GITHUB_TOKEN"}
    host.delenv("COPILOT_GITHUB_TOKEN")
    assert provider_vars(runner._build_env_vars()) == {"GH_TOKEN"}
    host.delenv("GH_TOKEN")
    assert provider_vars(runner._build_env_vars()) == {"GITHUB_TOKEN"}


@pytest.mark.parametrize("agent", ["copilot", "claudecode", "cursor", "debug", "autosubmit", "opencode"])
def test_unused_agent_endpoint_is_not_shared(host, agent):
    host.setenv("AGENT_API_KEY", "custom-secret")
    host.setenv("AGENT_API_BASE", "https://proxy.example.test/v1")
    env = make_runner(agent, "openai/model")._build_env_vars()
    assert "AGENT_API_KEY" not in env and "AGENT_API_BASE" not in env


@pytest.mark.parametrize(("agent", "model"), [("codex", None), (None, "gpt-5")])
def test_agent_or_model_alone_is_enough_to_narrow(host, agent, model):
    host.delenv("OPENAI_API_BASE")
    host.delenv("OPENAI_BASE_URL")
    policy = InternetPolicy.from_mode("open", agent_name=agent, model_id=model)

    env = ContainerRunner(ContainerConfig(internet_policy=policy))._build_env_vars()

    assert provider_vars(env) == {"OPENAI_API_KEY"}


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


@pytest.fixture
def login(host, tmp_path):
    auth = tmp_path / "eval" / "auth.json"
    auth.parent.mkdir()
    auth.write_text('{"auth_mode":"chatgpt","tokens":{"access_token":"fixture"}}')
    return auth


@pytest.mark.parametrize(
    ("agent", "model", "extra"),
    [
        ("stratus", "openai/gpt-5", {}),
        ("autosubmit", "gpt-5", {}),
        ("codex", "gpt-5", {"AGENT_API_BASE": "https://lab.example/v1", "AGENT_API_KEY": "agent"}),
        ("codex", "gpt-5", {"AGENT_API_BASE": "https://lab.example/v1"}),
        ("codex", "gpt-5", {"AGENT_MODEL_ID": "bedrock/us.openai.gpt-5"}),
    ],
)
def test_no_incidental_codex_login(login, agent, model, extra):
    runner = make_runner(agent, model)
    try:
        args = runner._build_base_docker_args(extra)
        assert not any("/root/.codex/" in arg for arg in args)
        if agent == "codex":
            assert "OPENAI_API_KEY" not in runner._build_env_vars(extra)
    finally:
        runner.close()


def test_codex_login_and_egress_use_the_same_source(login, host):
    host.setenv("OPENAI_API_BASE", "https://unused.example.test/v1")
    host.setenv("OPENAI_BASE_URL", "https://unused.example.test/v1")
    policy = InternetPolicy.from_mode("filtered", agent_name="codex", model_id="gpt-5")
    runner = ContainerRunner(ContainerConfig(internet_policy=policy))
    env = runner._build_env_vars()
    assert "OPENAI_API_KEY" not in env
    assert "OPENAI_API_BASE" not in env and "OPENAI_BASE_URL" not in env
    assert EndpointRule("chatgpt.com", 443) in runner._configured_egress_rules(env)
    runner.config.codex_auth = "none"
    env = runner._build_env_vars()
    assert env["AGENT_API_KEY"] == "secret"
    assert env["AGENT_API_BASE"] == "https://unused.example.test/v1"
    assert EndpointRule("chatgpt.com", 443) not in runner._configured_egress_rules(env)


@pytest.mark.parametrize("contents", ["bad json", '{"auth_mode":"chatgpt","tokens":{}}'])
def test_invalid_codex_profile_does_not_forward_file_or_fall_back_to_host_key(login, contents):
    login.write_text(contents)
    runner = make_runner("codex", "gpt-5")
    try:
        env = runner._build_env_vars()
        assert "OPENAI_API_KEY" not in env and "AGENT_API_KEY" not in env
        assert not any(":/root/.codex/" in arg for arg in runner._build_base_docker_args())
    finally:
        runner.close()


def test_shared_judge_auth_is_explicit(login):
    runner = make_runner("codex", "gpt-5")
    runner.config.forward_host_credentials = False
    try:
        assert not any("/root/.codex/" in arg for arg in runner._build_base_docker_args())
        runner.config.codex_auth = "shared"
        assert f"{login}:/root/.codex/auth.json:rw" in runner._build_base_docker_args()
    finally:
        runner.close()


@pytest.mark.parametrize("agent", ["mini-sre", "stratus"])
def test_kickoff_selects_bare_bedrock_profile_and_egress_together(host, agent):
    policy = InternetPolicy.from_mode("filtered", agent_name=agent, model_id="gpt-5")
    runner = ContainerRunner(ContainerConfig(internet_policy=policy))
    extra = {"AGENT_MODEL_ID": "us.anthropic.claude-sonnet-4-5-20250929-v1:0", "AWS_REGION_NAME": "us-east-2"}
    host.delenv("AWS_BEDROCK_RUNTIME_ENDPOINT")
    host.delenv("AWS_STS_ENDPOINT")
    env = runner._build_env_vars(extra)
    assert env["AWS_ACCESS_KEY_ID"] == "secret"
    assert "OPENAI_API_KEY" not in env
    assert EndpointRule("bedrock-runtime.us-east-2.amazonaws.com", 443) in runner._configured_egress_rules(env)
    assert not provider_vars(make_runner(agent, "us.anthropic.claude-not-a-profile")._build_env_vars())
