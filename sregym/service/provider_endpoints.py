"""Resolve model and authentication endpoints before an agent starts."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from clients.harness.bedrock import bedrock_region, is_bedrock_model
from clients.opencode.opencode_agent import PROVIDER_ENV_VARS
from sregym.service.internet_policy import EndpointRule, InternetPolicy


@dataclass(frozen=True)
class ProviderEndpoint:
    default_url: str | None = None
    environment_variables: tuple[str, ...] = ()
    # None uses the registry key; an empty tuple denotes a CLI-only provider.
    litellm_prefixes: tuple[str, ...] | None = None
    variable_prefixes: tuple[str, ...] = ()  # host variables forwarded to an agent that uses this provider


# Gemini models run through either Google API, and both read the GOOGLE_ variables.
GOOGLE_VARIABLE_PREFIXES = ("GEMINI_", "GOOGLE_", "VERTEX")

# Keep a provider's default, configuration keys, and model aliases together.
# Providers without a default use the explicit authentication flows below.
PROVIDERS = {
    "anthropic": ProviderEndpoint(
        "https://api.anthropic.com",
        ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_BASE"),
        ("anthropic", "anthropic_text"),
        ("ANTHROPIC_",),
    ),
    "claude-code": ProviderEndpoint(litellm_prefixes=(), variable_prefixes=("ANTHROPIC_", "CLAUDE_CODE_")),
    "deepseek": ProviderEndpoint("https://api.deepseek.com", ("DEEPSEEK_API_BASE",), variable_prefixes=("DEEPSEEK_",)),
    "gemini": ProviderEndpoint(
        "https://generativelanguage.googleapis.com",
        ("GEMINI_API_BASE",),
        variable_prefixes=GOOGLE_VARIABLE_PREFIXES,
    ),
    "groq": ProviderEndpoint("https://api.groq.com", ("GROQ_API_BASE",), variable_prefixes=("GROQ_",)),
    "huggingface": ProviderEndpoint(
        "https://router.huggingface.co",
        ("HF_API_BASE", "HUGGINGFACE_API_BASE"),
        variable_prefixes=("HF_", "HUGGINGFACE_"),
    ),
    "mistral": ProviderEndpoint("https://api.mistral.ai", ("MISTRAL_API_BASE",), variable_prefixes=("MISTRAL_",)),
    "moonshot": ProviderEndpoint("https://api.moonshot.ai", ("MOONSHOT_API_BASE",), variable_prefixes=("MOONSHOT_",)),
    "openai": ProviderEndpoint(
        "https://api.openai.com",
        ("OPENAI_API_BASE", "OPENAI_BASE_URL"),
        ("openai", "text-completion-openai", "custom_openai"),
        ("OPENAI_",),
    ),
    "openrouter": ProviderEndpoint(
        "https://openrouter.ai", ("OPENROUTER_API_BASE",), variable_prefixes=("OPENROUTER_",)
    ),
    "xai": ProviderEndpoint("https://api.x.ai", ("XAI_API_BASE",), variable_prefixes=("XAI_",)),
    "zai-coding-plan": ProviderEndpoint("https://api.z.ai", ("ZAI_API_BASE",), ("zai",), ("ZAI_", "GLM_", "ZHIPU_")),
    "bedrock": ProviderEndpoint(variable_prefixes=("AWS_",)),
    "vertex": ProviderEndpoint(
        litellm_prefixes=("vertex_ai", "vertex_ai_beta"), variable_prefixes=GOOGLE_VARIABLE_PREFIXES
    ),
    "azure": ProviderEndpoint(litellm_prefixes=("azure", "azure_text"), variable_prefixes=("AZURE_",)),
    "watsonx": ProviderEndpoint(
        litellm_prefixes=("watsonx", "watsonx_text"), variable_prefixes=("WATSONX_", "WX_", "WML_")
    ),
    "custom": ProviderEndpoint(litellm_prefixes=("custom", "ollama", "ollama_chat")),
    "github-copilot": ProviderEndpoint(
        "https://api.githubcopilot.com", litellm_prefixes=(), variable_prefixes=("COPILOT_", "GITHUB_", "GH_")
    ),
    "llama": ProviderEndpoint("https://api.llama.com", litellm_prefixes=("meta_llama",), variable_prefixes=("LLAMA_",)),
    "opencode": ProviderEndpoint("https://opencode.ai", litellm_prefixes=()),
    "cursor": ProviderEndpoint(litellm_prefixes=(), variable_prefixes=("CURSOR_",)),
}

LITELLM_PROVIDERS = {
    prefix: name
    for name, endpoint in PROVIDERS.items()
    for prefix in ((name,) if endpoint.litellm_prefixes is None else endpoint.litellm_prefixes)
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


@dataclass(frozen=True)
class CodexAuth:
    path: Path
    subscription: bool


def codex_auth(environment: Mapping[str, str]) -> CodexAuth | None:
    """Identify the selected login for both setup and Docker without retaining the token."""
    path = Path(environment.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"
    if path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK):
        return None
    try:
        auth = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(auth, dict):
        return None
    # Explicit mode wins; legacy files prefer the API key over subscription tokens.
    mode = auth.get("auth_mode")
    if mode in ("chatgpt", "chatgptAuthTokens"):
        return CodexAuth(path, subscription=True)
    if auth.get("OPENAI_API_KEY"):
        return CodexAuth(path, subscription=False)
    if mode is None and auth.get("OPENAI_API_KEY") is None and isinstance(auth.get("tokens"), dict):
        return CodexAuth(path, subscription=True)
    return None


def uses_agent_api(agent: str, model: str) -> bool:
    """Only these drivers consume AGENT_API_BASE and AGENT_API_KEY."""
    return (
        agent in {"stratus", "mini-sre"}
        or (agent == "codex" and not is_bedrock_model(model))
        or (agent == "opencode" and model.startswith("local/"))
    )


@cache
def _bedrock_profiles() -> frozenset[str]:
    # Importing LiteLLM can fetch a *remote* model map. Only the installed
    # catalogue may authorize an implicit AWS mount. Explicit bedrock/ still
    # works when the catalogue isn't installed or changes format.
    try:
        path = distribution("litellm").locate_file("litellm/model_prices_and_context_window_backup.json")
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (PackageNotFoundError, OSError, ValueError):
        return frozenset()
    if not isinstance(entries, dict):
        return frozenset()
    return frozenset(
        name
        for name, info in entries.items()
        if isinstance(info, dict) and info.get("litellm_provider") in ("bedrock", "bedrock_converse")
    )


def is_bedrock_profile(model: str) -> bool:
    """A regional-looking name alone must not grant access to ~/.aws."""
    return model.startswith(("us.", "eu.", "apac.", "global.")) and model in _bedrock_profiles()


def opencode_provider(model: str) -> str:
    """Use the same exact provider IDs as OpenCodeAgent, not LiteLLM aliases."""
    provider, _, name = model.partition("/")
    if not name.strip() or provider not in PROVIDER_ENV_VARS:
        raise ValueError("Expected a supported OpenCode model in provider/model format")
    return provider


def agent_provider(agent: str, model: str, environment: Mapping[str, str]) -> str:
    """Return the PROVIDERS entry whose credentials this agent needs, or raise ValueError if unknown."""
    agent = agent.casefold()
    if agent in {"codex", "claudecode"} and is_bedrock_model(model):
        return "bedrock"
    if agent in {"autosubmit", "debug", "demo"}:
        return "custom"
    if agent == "opencode":
        provider = opencode_provider(model)
        return {"local": "custom", "amazon-bedrock": "bedrock", "google": "gemini"}.get(provider, provider)
    # A third-party CLI can serve Claude or Gemini under its own login. Only
    # infer a provider from a bare model for our model-driven clients.
    if agent and agent not in AGENT_PROVIDERS and agent not in {"stratus", "mini-sre"} and "/" not in model:
        raise ValueError(f"Cannot infer credentials for agent '{agent}' from a bare model")
    # Choose an explicit endpoint before interpreting the model. A compatible
    # server may serve arbitrary names, even ones that look like another vendor.
    if uses_agent_api(agent, model) and _first_value(environment, "AGENT_API_BASE"):
        return "custom"
    if not agent and model.startswith("amazon-bedrock/"):
        return "bedrock"
    if agent not in AGENT_PROVIDERS and model.casefold().startswith(("sagemaker/", "sagemaker_chat/", "bedrock-")):
        return "bedrock"  # other AWS model IDs accepted in open mode
    return AGENT_PROVIDERS.get(agent) or _provider_from_model(model)


def is_provider_variable(name: str, provider: str | None = None) -> bool:
    """Whether an environment variable belongs to the given provider, or to any provider."""
    providers = PROVIDERS.values() if provider is None else (PROVIDERS[provider],)
    return any(name.startswith(item.variable_prefixes) for item in providers)


def agent_credential_vars(
    agent: str, model: str, environment: Mapping[str, str], provider: str | None, candidates: list[str]
) -> set[str]:
    """Select host variables according to the driver's actual authentication precedence."""
    litellm = agent in {"stratus", "mini-sre"}
    custom_base = uses_agent_api(agent, model) and _first_value(environment, "AGENT_API_BASE")
    dedicated_key = litellm and provider != "bedrock" and _first_value(environment, "AGENT_API_KEY")
    if custom_base or dedicated_key:
        names = {"AGENT_API_KEY"}
        if custom_base:
            names.add("AGENT_API_BASE")
        elif provider:
            names.update(PROVIDERS[provider].environment_variables)
        if litellm and model.startswith(("azure/", "azure_text/")):
            names.add("AZURE_API_VERSION")
            if not custom_base:
                names.update(("AZURE_API_BASE", "AZURE_OPENAI_ENDPOINT", "AZURE_RESOURCE_NAME"))
        return names

    if not provider:
        return set()
    if agent == "gemini":
        if _uses_vertex_ai(environment):
            return {
                "GOOGLE_GENAI_USE_VERTEXAI",
                "GOOGLE_CLOUD_PROJECT",
                "GOOGLE_CLOUD_LOCATION",
                "GOOGLE_VERTEX_BASE_URL",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "GOOGLE_API_KEY",
            }
        key = "GEMINI_API_KEY" if environment.get("GEMINI_API_KEY") else "GOOGLE_API_KEY"
        return {key, "GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE"}
    if agent == "opencode" and provider != "bedrock":
        return set(PROVIDER_ENV_VARS[opencode_provider(model)])
    if agent == "copilot":
        if _first_value(environment, "COPILOT_PROVIDER_BASE_URL"):
            return {"COPILOT_PROVIDER_BASE_URL", "COPILOT_PROVIDER_TYPE", "COPILOT_PROVIDER_API_KEY"}
        for token in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
            if _first_value(environment, token):
                return {token}
        return set()

    names = {name for name in candidates if is_provider_variable(name, provider)}
    if provider == "claude-code" and environment.get("CLAUDE_CODE_OAUTH_TOKEN"):
        names.discard("ANTHROPIC_API_KEY")
    return names


def apply_client_aliases(agent: str, provider: str | None, env: dict[str, str]) -> None:
    """Translate a provider override to the spelling read by this specific SDK."""
    if agent == "gemini":
        if _uses_vertex_ai(env):
            env["GOOGLE_GENAI_USE_VERTEXAI"] = "true"
            return
        if env.get("GOOGLE_API_KEY") and not env.get("GEMINI_API_KEY"):
            env["GEMINI_API_KEY"] = env.pop("GOOGLE_API_KEY")
        source, target = "GEMINI_API_BASE", "GOOGLE_GEMINI_BASE_URL"
    elif agent == "codex" and provider == "openai":
        # Native Codex can ignore OPENAI_BASE_URL. Use the driver's explicit
        # Responses provider when the OpenAI endpoint + key are selected together.
        base = _first_value(env, "OPENAI_API_BASE", "OPENAI_BASE_URL")
        if base and env.get("OPENAI_API_KEY") and not env.get("AGENT_API_BASE"):
            env["AGENT_API_BASE"] = base
            env["AGENT_API_KEY"] = env.pop("OPENAI_API_KEY")
            env.pop("OPENAI_API_BASE", None)
            env.pop("OPENAI_BASE_URL", None)
        return
    elif provider == "claude-code":
        source, target = "ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL"
    elif agent in {"stratus", "mini-sre"} and provider == "mistral":
        # LiteLLM's chat adapter ignores MISTRAL_API_BASE but accepts api_base.
        source, target = "MISTRAL_API_BASE", "AGENT_API_BASE"
    else:
        return
    if env.get(source) and not env.get(target):
        env[target] = env[source]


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

    if agent in {"autosubmit", "debug", "demo"}:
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
        base = _configured_url(
            environment, "GOOGLE_VERTEX_BASE_URL" if provider == "vertex" else "GOOGLE_GEMINI_BASE_URL"
        )
        if base:
            return _rules_from_urls((base, "https://oauth2.googleapis.com") if provider == "vertex" else (base,))
        return _provider_rules(provider, environment)
    if agent == "copilot":
        custom_base = _configured_url(environment, "COPILOT_PROVIDER_BASE_URL")
        if custom_base:
            return (EndpointRule.host_from_url(custom_base),)
        return _provider_rules("github-copilot", environment)
    if agent == "opencode":
        provider = opencode_provider(model)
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
        if prefix in LITELLM_PROVIDERS and normalized.partition("/")[2].strip():
            return LITELLM_PROVIDERS[prefix]
    elif is_bedrock_profile(model):
        return "bedrock"
    elif normalized.startswith("claude"):
        return "anthropic"
    elif normalized.startswith("gemini"):
        return "gemini"
    elif normalized.startswith("deepseek"):
        return "deepseek"
    elif normalized.startswith(("gpt-", "chatgpt-", "codex-", "o1", "o3", "o4", "ft:")):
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
