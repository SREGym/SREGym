"""Cross-check container credentials and destinations against the drivers' contracts."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from clients.opencode.opencode_agent import PROVIDER_ENV_VARS
from sregym.service.container_runner import ContainerConfig, ContainerRunner, ExecInput
from sregym.service.internet_policy import InternetPolicy
from sregym.service.provider_endpoints import LITELLM_PROVIDERS
from sregym.setup_check import SetupChecker, SetupCheckOptions, Status


def test_registered_container_agents_have_credential_coverage():
    registry = yaml.safe_load((Path(__file__).parents[2] / "agents.yaml").read_text())
    assert {a["name"] for a in registry["agents"] if a.get("container_isolation", True)} == {
        "stratus",
        "mini-sre",
        "autosubmit",
        "debug",
        "opencode",
        "copilot",
        "codex",
        "claudecode",
        "claudecode_radar",
        "gemini",
        "cursor",
        "holmesgpt",
    }


# This is the OpenCode client's registry, not LiteLLM's list of provider prefixes.
OPENCODE_CASES = {
    "amazon-bedrock": ("AWS_ACCESS_KEY_ID", "bedrock-runtime.us-west-2.amazonaws.com"),
    "anthropic": ("ANTHROPIC_API_KEY", "api.anthropic.com"),
    "azure": ("AZURE_API_KEY", "lab.openai.azure.com"),
    "deepseek": ("DEEPSEEK_API_KEY", "api.deepseek.com"),
    "github-copilot": ("GITHUB_TOKEN", "api.githubcopilot.com"),
    "google": ("GEMINI_API_KEY", "generativelanguage.googleapis.com"),
    "groq": ("GROQ_API_KEY", "api.groq.com"),
    "huggingface": ("HF_TOKEN", "router.huggingface.co"),
    "llama": ("LLAMA_API_KEY", "api.llama.com"),
    "local": ("AGENT_API_KEY", "lab.example"),
    "mistral": ("MISTRAL_API_KEY", "api.mistral.ai"),
    "openai": ("OPENAI_API_KEY", "api.openai.com"),
    "xai": ("XAI_API_KEY", "api.x.ai"),
    "opencode": (None, "opencode.ai"),
    "zai-coding-plan": ("ZAI_API_KEY", "api.z.ai"),
}


def test_all_opencode_providers_covered():
    assert OPENCODE_CASES.keys() == PROVIDER_ENV_VARS.keys()


def test_litellm_knows_each_model_prefix(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    for prefix in LITELLM_PROVIDERS:
        assert litellm.get_llm_provider(model=f"{prefix}/model")[1] == prefix


def runner_for(agent, model, mode="filtered"):
    policy = InternetPolicy.from_mode(mode, agent_name=agent, model_id=model)
    return ContainerRunner(ContainerConfig(internet_policy=policy))


def test_gemini_gateway_selects_api_key_without_storing_it(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://gemini.example")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    runner = runner_for("gemini", "gemini-2.5-pro", "open")
    try:
        cmd = runner.build_docker_command(ExecInput(command="true"))
        mount = next(arg for arg in cmd if arg.endswith(":/root/.gemini/settings.json:ro"))
        settings = Path(mount.split(":")[0])
        assert json.loads(settings.read_text()) == {"security": {"auth": {"selectedType": "gemini-api-key"}}}
    finally:
        runner.close()
    assert not settings.exists()


@pytest.mark.parametrize("provider", OPENCODE_CASES)
def test_opencode_credentials_and_destination_match_driver(monkeypatch, provider):
    for name in ContainerRunner.API_KEY_VARS:
        monkeypatch.delenv(name, raising=False)
    host = {key: "marker" for key, _ in OPENCODE_CASES.values() if key}
    host.update(
        AWS_REGION="us-west-2",
        AWS_SECRET_ACCESS_KEY="marker",
        AZURE_RESOURCE_NAME="lab",
        AGENT_API_BASE="https://lab.example/v1",
        CLAUDE_CODE_OAUTH_TOKEN="marker",
        GH_TOKEN="marker",
    )
    for name, value in host.items():
        monkeypatch.setenv(name, value)
    model = f"{provider}/model"
    runner = runner_for("opencode", model)
    env = runner._build_env_vars()
    key, url = OPENCODE_CASES[provider]
    expected = {key} if key else set()
    if provider == "amazon-bedrock":
        expected.add("AWS_SECRET_ACCESS_KEY")
    assert {k for k, v in env.items() if v == "marker"} == expected
    hosts = {r.host for r in runner._configured_egress_rules(env)} - {"host.docker.internal"}
    assert hosts == ({url, "sts.us-west-2.amazonaws.com"} if provider == "amazon-bedrock" else {url})
    if provider != "amazon-bedrock":
        options = SetupCheckOptions(agent="opencode", model=model, environment=env, live_judge=False)
        assert SetupChecker(options)._check_agent_credentials().status == Status.OK


@pytest.mark.parametrize(
    ("agent", "model"),
    [
        ("kiro", "claude-sonnet-4-5"),
        ("agy", "gemini-2.5-pro"),
        ("opencode", "gpt-4o"),
        ("stratus", "claude-private/lab"),
        ("mini-sre", "gpt-proxy/mine"),
        ("opencode", "bedrock/model"),
        ("opencode", "openrouter/anthropic/claude"),
        ("mini-sre", "github-copilot/gpt-5"),
        ("stratus", "claude-code/claude-sonnet-4-5"),
        ("mini-sre", "google/gemini-2.5-pro"),
        ("stratus", "amazon-bedrock/model"),
        ("mini-sre", "llama/Llama-4"),
        ("stratus", "zai-coding-plan/glm-5"),
    ],
)
def test_unrecognized_routes_do_not_inherit_credentials(monkeypatch, agent, model):
    monkeypatch.setenv("AGENT_MODEL_ID", "gpt-5")
    monkeypatch.delenv("AGENT_API_BASE", raising=False)
    monkeypatch.delenv("AGENT_API_KEY", raising=False)
    for key in ContainerRunner.PROVIDER_VARS:
        monkeypatch.setenv(key, "marker")
    runner = runner_for(agent, model, "open")
    env = runner._build_env_vars({"MY_PRIVATE_API_KEY": "user-supplied"})
    assert env["AGENT_MODEL_ID"] == model
    assert env["MY_PRIVATE_API_KEY"] == "user-supplied"
    assert not set(env).intersection(ContainerRunner.PROVIDER_VARS)
    assert not runner._credential_plan().mount_aws
    with pytest.raises(ValueError):
        runner_for(agent, model)._configured_egress_rules(env)


# Observe the installed SDK's outbound request, not just our own lookup table.
@pytest.mark.parametrize(
    ("model", "key", "target"),
    [
        ("openai/gpt-4o", "OPENAI_API_KEY", "api.openai.com"),
        ("custom_openai/lab", "OPENAI_API_KEY", "api.openai.com"),
        ("anthropic/claude-3-5-haiku-latest", "ANTHROPIC_API_KEY", "api.anthropic.com"),
        ("gemini/gemini-2.5-pro", "GEMINI_API_KEY", "generativelanguage.googleapis.com"),
        ("deepseek/deepseek-chat", "DEEPSEEK_API_KEY", "api.deepseek.com"),
        ("groq/llama-3.3-70b-versatile", "GROQ_API_KEY", "api.groq.com"),
        ("huggingface/meta-llama/model", "HUGGINGFACE_API_KEY", "router.huggingface.co"),
        ("mistral/mistral-small-latest", "MISTRAL_API_KEY", "api.mistral.ai"),
        ("moonshot/kimi-k2", "MOONSHOT_API_KEY", "api.moonshot.ai"),
        ("openrouter/anthropic/claude-3.5-sonnet", "OPENROUTER_API_KEY", "openrouter.ai"),
        ("xai/grok-4", "XAI_API_KEY", "api.x.ai"),
        ("zai/glm-5", "ZAI_API_KEY", "api.z.ai"),
        ("azure/mydeployment", "AZURE_API_KEY", "lab.openai.azure.com"),
        ("watsonx/ibm/granite-13b-chat-v2", "WATSONX_TOKEN", "watsonx.example"),
        ("meta_llama/Llama-4", "LLAMA_API_KEY", "api.llama.com"),
    ],
)
def test_litellm_wire_destination_and_auth(monkeypatch, model, key, target):
    import httpx

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    for name in ContainerRunner.API_KEY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key, "test-provider-marker")
    monkeypatch.setenv("AZURE_API_VERSION", "2025-01-01-preview")
    monkeypatch.setenv("AZURE_API_BASE", "https://lab.openai.azure.com")
    monkeypatch.setenv("WATSONX_URL", "https://watsonx.example")
    monkeypatch.setenv("WATSONX_PROJECT_ID", "test")
    runner = runner_for("mini-sre", model)
    env = runner._build_env_vars()
    assert env.get(key) == "test-provider-marker"
    rules = runner._configured_egress_rules(env)
    assert target in {rule.host for rule in rules}

    class Sent(BaseException):
        """Stop at the HTTP boundary, outside the SDK's exception/retry handling."""

    def capture(client, request, **kwargs):
        if request.method == "GET" and request.url.host == "huggingface.co":
            return httpx.Response(200, request=request, json={"model_type": "llama"})
        assert request.method == "POST"
        assert request.url.host == target
        assert "test-provider-marker" in str(request.headers.raw) or "test-provider-marker" in str(request.url)
        raise Sent

    monkeypatch.setattr(httpx.Client, "send", capture)
    with patch.dict(os.environ, env, clear=True), pytest.raises(Sent):
        litellm.completion(model=model, messages=[{"role": "user", "content": "ok"}], num_retries=0)


@pytest.mark.parametrize(
    ("agent", "model", "source", "consumer"),
    [
        ("gemini", "gemini-2.5-pro", "GEMINI_API_BASE", "GOOGLE_GEMINI_BASE_URL"),
        ("gemini", "gemini-2.5-pro", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_GEMINI_BASE_URL"),
        ("claudecode", "claude-sonnet-4-5", "ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL"),
        ("codex", "gpt-5", "OPENAI_API_BASE", "AGENT_API_BASE"),
        ("codex", "gpt-5", "OPENAI_BASE_URL", "AGENT_API_BASE"),
        ("mini-sre", "mistral/mistral-small-latest", "MISTRAL_API_BASE", "AGENT_API_BASE"),
        ("stratus", "huggingface/meta-llama/model", "HF_API_BASE", "HF_API_BASE"),
    ],
)
def test_endpoint_override_reaches_the_actual_client(monkeypatch, tmp_path, agent, model, source, consumer):
    for key in ContainerRunner.API_KEY_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    url = "https://models.example:8443/tenant"
    monkeypatch.setenv(source, url)
    if agent == "codex":
        monkeypatch.setenv("OPENAI_API_KEY", "endpoint-key")
    runner = runner_for(agent, model)
    env = runner._build_env_vars()
    assert env.get(consumer) == url
    if agent == "codex":
        assert env["AGENT_API_KEY"] == "endpoint-key"
        assert "OPENAI_API_KEY" not in env
    assert {(r.host, r.port) for r in runner._configured_egress_rules(env) if r.host != "host.docker.internal"} == {
        ("models.example", 8443)
    }
