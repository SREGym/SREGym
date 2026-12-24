"""Resolve model and authentication endpoints before an agent starts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from clients.harness.bedrock import bedrock_region, is_bedrock_model
from sregym.service.internet_policy import EndpointRule, InternetPolicy


@dataclass(frozen=True)
class ProviderEndpoint:
    default_url: str | None = None
    environment_variables: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    variable_prefixes: tuple[str, ...] = ()  # host variables forwarded to an agent that uses this provider


# Gemini models run through either Google API, and both read the GOOGLE_ variables.
GOOGLE_VARIABLE_PREFIXES = ("GEMINI_", "GOOGLE_", "VERTEX")

# Keep a provider's default, configuration keys, and model aliases together.
# Providers without a default use the explicit authentication flows below.
PROVIDERS = {
    "anthropic": ProviderEndpoint(
        "https://api.anthropic.com",
        ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_BASE"),
        ("anthropic_text",),
        ("ANTHROPIC_",),
    ),
    "claude-code": ProviderEndpoint(variable_prefixes=("ANTHROPIC_", "CLAUDE_CODE_")),
    "deepseek": ProviderEndpoint("https://api.deepseek.com", ("DEEPSEEK_API_BASE",), variable_prefixes=("DEEPSEEK_",)),
    "gemini": ProviderEndpoint(
        "https://generativelanguage.googleapis.com",
        ("GEMINI_API_BASE",),
        ("google", "google_ai_studio"),
        GOOGLE_VARIABLE_PREFIXES,
    ),
    "groq": ProviderEndpoint("https://api.groq.com", ("GROQ_API_BASE",), variable_prefixes=("GROQ_",)),
    "huggingface": ProviderEndpoint("https://router.huggingface.co", ("HF_ENDPOINT",), variable_prefixes=("HF_",)),
    "mistral": ProviderEndpoint("https://api.mistral.ai", ("MISTRAL_API_BASE",), variable_prefixes=("MISTRAL_",)),
    "moonshot": ProviderEndpoint("https://api.moonshot.ai", ("MOONSHOT_API_BASE",), variable_prefixes=("MOONSHOT_",)),
    "openai": ProviderEndpoint(
        "https://api.openai.com",
        ("OPENAI_API_BASE", "OPENAI_BASE_URL"),
        ("text-completion-openai",),
        ("OPENAI_",),
    ),
    "openrouter": ProviderEndpoint(
        "https://openrouter.ai", ("OPENROUTER_API_BASE",), variable_prefixes=("OPENROUTER_",)
    ),
    "xai": ProviderEndpoint("https://api.x.ai", ("XAI_API_BASE",), variable_prefixes=("XAI_",)),
    "zai-coding-plan": ProviderEndpoint(
        "https://api.z.ai", ("ZAI_API_BASE",), ("zai", "zhipu"), ("ZAI_", "GLM_", "ZHIPU_")
    ),
    "bedrock": ProviderEndpoint(aliases=("amazon-bedrock",), variable_prefixes=("AWS_",)),
    "vertex": ProviderEndpoint(aliases=("vertex_ai", "vertex_ai_beta"), variable_prefixes=GOOGLE_VARIABLE_PREFIXES),
    "azure": ProviderEndpoint(aliases=("azure_text",), variable_prefixes=("AZURE_",)),
    "watsonx": ProviderEndpoint(aliases=("watsonx_text",), variable_prefixes=("WATSONX_", "WX_", "WML_")),
    "custom": ProviderEndpoint(aliases=("custom_openai", "ollama", "ollama_chat")),
    "github-copilot": ProviderEndpoint("https://api.githubcopilot.com", variable_prefixes=("COPILOT_", "GITHUB_")),
    "llama": ProviderEndpoint("https://api.llama.com", aliases=("meta_llama",), variable_prefixes=("LLAMA_",)),
    "opencode": ProviderEndpoint("https://opencode.ai"),
    "cursor": ProviderEndpoint(variable_prefixes=("CURSOR_",)),
}

# Agent CLIs that talk to one provider whatever the model is called.
AGENT_PROVIDERS = {
    "claudecode": "claude-code",
    "claudecode_radar": "claude-code",
    "codex": "openai",
    "copilot": "github-copilot",
    "cursor": "cursor",
    "gemini": "gemini",
}


def agent_provider(agent: str, model: str, environment: Mapping[str, str]) -> str:
    """Return the PROVIDERS entry whose credentials this agent needs, or raise ValueError if unknown."""
    agent = agent.casefold()
    if agent in {"codex", "claudecode"} and is_bedrock_model(model):
        return "bedrock"
    if agent in {"autosubmit", "debug"} or (agent == "opencode" and model.casefold().startswith("local/")):
        return "custom"
    provider = AGENT_PROVIDERS.get(agent) or _provider_from_model(model)
    if provider == "custom" and model.casefold().startswith("custom_openai/"):
        provider = "openai"  # LiteLLM falls back to OPENAI_API_KEY for these
    # These agents send AGENT_API_KEY to AGENT_API_BASE, so the vendor's own key on the host is not theirs.
    if (
        provider in {"openai", "anthropic"}
        and agent in {"codex", "stratus", "mini-sre"}
        and _first_value(environment, "AGENT_API_BASE")
        and _first_value(environment, "AGENT_API_KEY")
    ):
        return "custom"
    return provider


def is_provider_variable(name: str, provider: str | None = None) -> bool:
    """Whether an environment variable belongs to the given provider, or to any provider."""
    providers = PROVIDERS.values() if provider is None else (PROVIDERS[provider],)
    return any(name.startswith(item.variable_prefixes) for item in providers)


def provider_endpoint_rules(
    policy: InternetPolicy,
    environment: Mapping[str, str],
    *,
    codex_subscription_auth: bool = False,
) -> tuple[EndpointRule, ...]:
    """Return the fixed provider destinations for one evaluated agent."""
    if not policy.is_filtered or not policy.agent_name:
        return ()

    agent = policy.agent_name.casefold()
    model = (policy.model_id or "").strip()

    if agent in {"autosubmit", "debug"}:
        return ()
    # bedrock/<inference-profile> runs Claude Code and Codex on Bedrock, not the vendor API.
    # Their CLIs read AWS_REGION, so allow that region rather than LiteLLM's AWS_REGION_NAME.
    if agent in {"codex", "claudecode"} and is_bedrock_model(model):
        region = bedrock_region(environment)
        return _provider_rules("bedrock", {**environment, "AWS_REGION_NAME": region} if region else environment)
    if agent == "codex":
        custom_base = _configured_url(environment, "AGENT_API_BASE")
        if custom_base:
            return (EndpointRule.host_from_url(custom_base),)
        if codex_subscription_auth:
            return _rules_from_urls(("https://chatgpt.com", "https://auth.openai.com"))
        return _rules_from_urls((_provider_url("openai", environment),))
    if agent in ("claudecode", "claudecode_radar"):
        urls = [_provider_url("anthropic", environment)]
        if environment.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip():
            urls.append("https://platform.claude.com")
        return _rules_from_urls(urls)
    if agent == "gemini":
        provider = "vertex" if _uses_vertex_ai(environment) else "gemini"
        return _provider_rules(provider, environment)
    if agent == "copilot":
        custom_base = _configured_url(environment, "COPILOT_PROVIDER_BASE_URL")
        if custom_base:
            return (EndpointRule.host_from_url(custom_base),)
        return _provider_rules("github-copilot", environment)
    if agent == "opencode":
        provider = model.partition("/")[0].casefold()
        if not provider or "/" not in model:
            raise ValueError("Filtered internet access requires an OpenCode model in provider/model format")
        if provider == "local":
            return _required_custom_base(environment, agent, model)
        return _provider_rules(provider, environment)
    if agent in {"stratus", "mini-sre"}:
        if _configured_url(environment, "AGENT_API_BASE"):
            return _required_custom_base(environment, agent, model)
        return _provider_rules(_provider_from_model(model), environment)

    raise ValueError(
        f"Filtered internet access does not know the model provider for agent '{policy.agent_name}'. "
        "Use a supported agent or run with --internet-access open."
    )


def _provider_from_model(model: str) -> str:
    normalized = model.strip().casefold()
    prefix = normalized.partition("/")[0]
    if "/" in normalized:
        for name, endpoint in PROVIDERS.items():
            if prefix == name or prefix in endpoint.aliases:
                return name
    if normalized.startswith("claude"):
        return "anthropic"
    if normalized.startswith("gemini"):
        return "gemini"
    if normalized.startswith("deepseek"):
        return "deepseek"
    if normalized.startswith(("gpt-", "chatgpt-", "codex-", "o1", "o3", "o4", "ft:")):
        return "openai"
    raise ValueError(
        f"Filtered internet access cannot determine the provider for model '{model}'. "
        "Set AGENT_API_BASE to the model API endpoint or use --internet-access open."
    )


def _provider_rules(provider: str, environment: Mapping[str, str]) -> tuple[EndpointRule, ...]:
    provider = provider.casefold()
    if provider == "google":
        provider = "vertex" if _uses_vertex_ai(environment) else "gemini"
    if provider == "custom":
        return _required_custom_base(environment, "stratus", environment.get("AGENT_MODEL_ID", ""))
    if provider in {"amazon-bedrock", "bedrock"}:
        region = _first_value(environment, "AWS_REGION_NAME", "AWS_REGION", "AWS_DEFAULT_REGION")
        if not region:
            raise ValueError("Filtered Bedrock access requires AWS_REGION_NAME, AWS_REGION, or AWS_DEFAULT_REGION")
        runtime = _configured_url(environment, "AWS_BEDROCK_RUNTIME_ENDPOINT")
        sts = _configured_url(environment, "AWS_STS_ENDPOINT")
        return _rules_from_urls(
            (
                runtime or f"https://bedrock-runtime.{region}.amazonaws.com",
                sts or f"https://sts.{region}.amazonaws.com",
            )
        )
    if provider == "vertex":
        location = _first_value(environment, "VERTEXAI_LOCATION", "VERTEX_LOCATION", "GOOGLE_CLOUD_LOCATION")
        if not location:
            location = "us-central1"
        return _rules_from_urls(
            (
                _vertex_url(location),
                "https://oauth2.googleapis.com",
            )
        )
    if provider == "azure":
        endpoint = _configured_url(environment, "AZURE_API_BASE", "AZURE_OPENAI_ENDPOINT")
        if endpoint:
            return (EndpointRule.host_from_url(endpoint),)
        resource = environment.get("AZURE_RESOURCE_NAME", "").strip()
        if resource:
            return _rules_from_urls((f"https://{resource}.openai.azure.com",))
        raise ValueError("Filtered Azure access requires AZURE_API_BASE, AZURE_OPENAI_ENDPOINT, or AZURE_RESOURCE_NAME")
    if provider == "watsonx":
        endpoint = _configured_url(environment, "WATSONX_API_BASE", "WATSONX_URL", "WX_URL", "WML_URL")
        if not endpoint:
            raise ValueError("Filtered WatsonX access requires WATSONX_API_BASE, WATSONX_URL, WX_URL, or WML_URL")
        iam = _configured_url(environment, "WATSONX_IAM_URL") or "https://iam.cloud.ibm.com"
        return _rules_from_urls((endpoint, iam))
    return _rules_from_urls((_provider_url(provider, environment),))


def _provider_url(provider: str, environment: Mapping[str, str]) -> str:
    endpoint = PROVIDERS.get(provider)
    if endpoint is None or endpoint.default_url is None:
        raise ValueError(
            f"Filtered internet access does not know the endpoint for provider '{provider}'. "
            "Set AGENT_API_BASE with a supported custom model or use --internet-access open."
        )
    return _configured_url(environment, *endpoint.environment_variables) or endpoint.default_url


def _vertex_url(location: str) -> str:
    """Match Vertex's global, multi-region, and regional API routing."""
    if location == "global":
        return "https://aiplatform.googleapis.com"
    if "-" not in location:
        return f"https://aiplatform.{location}.rep.googleapis.com"
    return f"https://{location}-aiplatform.googleapis.com"


def _required_custom_base(
    environment: Mapping[str, str],
    agent: str,
    model: str,
) -> tuple[EndpointRule, ...]:
    endpoint = _configured_url(environment, "AGENT_API_BASE")
    if not endpoint:
        raise ValueError(f"Filtered internet access requires AGENT_API_BASE for agent '{agent}' and model '{model}'")
    return (EndpointRule.host_from_url(endpoint),)


def _configured_url(environment: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        value = environment.get(name, "").strip()
        if not value:
            continue
        try:
            EndpointRule.host_from_url(value)
        except ValueError as exc:
            raise ValueError(f"{name} must be an HTTP(S) URL") from exc
        return value
    return None


def _first_value(environment: Mapping[str, str], *names: str) -> str | None:
    return next((environment[name].strip() for name in names if environment.get(name, "").strip()), None)


def _rules_from_urls(urls: tuple[str, ...] | list[str]) -> tuple[EndpointRule, ...]:
    return tuple(sorted({EndpointRule.host_from_url(url) for url in urls}))


def _uses_vertex_ai(environment: Mapping[str, str]) -> bool:
    return environment.get("GOOGLE_GENAI_USE_VERTEXAI", "").strip().casefold() in {"1", "true", "yes"}
