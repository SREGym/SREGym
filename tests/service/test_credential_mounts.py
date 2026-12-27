from pathlib import Path

import pytest

from sregym.service.container_runner import ContainerConfig, ContainerRunner, ExecInput
from sregym.service.internet_policy import InternetPolicy


def make_runner(**env_vars):
    """A runner with no filtered egress, so building args never invokes Docker."""
    return ContainerRunner(ContainerConfig(env_vars=env_vars, internet_policy=InternetPolicy.from_mode("open")))


@pytest.fixture(autouse=True)
def isolate_codex_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """A home directory holding ~/.aws, with no AWS state leaking from the host."""
    (tmp_path / ".aws").mkdir()
    for var in (*ContainerRunner.AWS_CREDENTIAL_VARS, *ContainerRunner.MODEL_ID_VARS):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def aws_mounts(args):
    return [args[i + 1] for i, item in enumerate(args) if item == "-v" and "/root/.aws" in args[i + 1]]


def test_aws_dir_not_mounted_without_aws_credentials(fake_home, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    runner = make_runner(AGENT_MODEL_ID="gpt-5")

    assert aws_mounts(runner._build_base_docker_args()) == []


def test_region_alone_does_not_mount_aws_dir(fake_home, monkeypatch):
    # Region says where to call, not which identity to call with.
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    runner = make_runner(AGENT_MODEL_ID="gpt-5")

    assert aws_mounts(runner._build_base_docker_args()) == []


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("AWS_PROFILE", "bedrock"),
        ("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE"),
        ("AWS_ROLE_ARN", "arn:aws:iam::111122223333:role/bedrock"),
        ("AWS_BEARER_TOKEN_BEDROCK", "token"),
    ],
)
def test_aws_dir_mounted_when_credentials_selected(fake_home, monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    runner = make_runner()

    assert aws_mounts(runner._build_base_docker_args()) == [f"{fake_home / '.aws'}:/root/.aws:ro"]


@pytest.mark.parametrize(
    "model_id",
    [
        "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "bedrock/converse/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "bedrock-claude-sonnet-4.5",
        "amazon-bedrock/anthropic.claude-v2",
        "sagemaker/jumpstart-model",
    ],
)
def test_aws_model_id_mounts_aws_dir_without_any_aws_var(fake_home, model_id):
    # A default profile in ~/.aws/config sets no AWS_* var, so the model id has
    # to keep the mount alive on its own.
    runner = make_runner(AGENT_MODEL_ID=model_id)

    assert aws_mounts(runner._build_base_docker_args()) == [f"{fake_home / '.aws'}:/root/.aws:ro"]


@pytest.mark.parametrize(
    "model_id",
    [
        "gpt-5",
        "anthropic/claude-sonnet-4-6-20250627",
        "local/qwen3",
        # Provider names that merely start with an AWS one.
        "bedrockery/local-model",
        "sagemakerless/mock",
    ],
)
def test_non_aws_model_id_does_not_mount_aws_dir(fake_home, model_id):
    runner = make_runner(AGENT_MODEL_ID=model_id)

    assert aws_mounts(runner._build_base_docker_args()) == []


def test_empty_kickoff_value_masks_the_host_var(fake_home, monkeypatch):
    # _build_env_flags lets ExecInput.env overwrite with "", so the container
    # never sees the host value; the gate must not mount on it either.
    monkeypatch.setenv("AWS_PROFILE", "production")
    runner = make_runner()
    exec_input = ExecInput(command="true", env={"AWS_PROFILE": ""})

    try:
        cmd = runner.build_docker_command(exec_input)
    finally:
        runner.cleanup_credential_tmps()

    assert aws_mounts(cmd) == []


def test_bedrock_judge_does_not_mount_into_agent_container(fake_home):
    # The judge runs host-side in the conductor, not in the agent container.
    runner = make_runner(
        AGENT_MODEL_ID="gpt-5",
        JUDGE_MODEL_ID="bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    )

    assert aws_mounts(runner._build_base_docker_args()) == []


def test_kickoff_env_reaches_the_gate(fake_home):
    # kickoff_env arrives via ExecInput, not config.env_vars or os.environ.
    runner = make_runner()
    exec_input = ExecInput(command="true", env={"AWS_PROFILE": "bedrock"})

    try:
        cmd = runner.build_docker_command(exec_input)
    finally:
        runner.cleanup_credential_tmps()

    assert aws_mounts(cmd) == [f"{fake_home / '.aws'}:/root/.aws:ro"]


def test_missing_aws_dir_mounts_nothing(monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "bedrock")
    runner = make_runner()

    assert aws_mounts(runner._build_base_docker_args()) == []


def _write_codex_subscription_auth(codex_dir):
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "auth.json").write_text('{"tokens": {"access_token": "tok"}}')


def _codex_filtered_runner():
    return ContainerRunner(
        ContainerConfig(
            internet_policy=InternetPolicy.from_mode("filtered", agent_name="codex"),
        )
    )


@pytest.mark.parametrize("home", ["", "  ", "empty-codex"])
def test_codex_explicit_home_never_falls_back_to_default_or_cwd(tmp_path, monkeypatch, home):
    monkeypatch.chdir(tmp_path)
    _write_codex_subscription_auth(tmp_path / ".codex")
    _write_codex_subscription_auth(tmp_path)
    (tmp_path / "empty-codex").mkdir()
    monkeypatch.setenv("CODEX_HOME", home)
    runner = _codex_filtered_runner()
    hosts = {rule.host for rule in runner._configured_egress_rules({"OPENAI_API_KEY": "test-key"})}
    assert "api.openai.com" in hosts
    assert "chatgpt.com" not in hosts
    assert "auth.openai.com" not in hosts
    monkeypatch.setattr(runner._egress, "docker_args", lambda: [])
    try:
        args = runner._build_base_docker_args()
        assert not any(":/root/.codex/" in arg for arg in args)
    finally:
        runner.cleanup_credential_tmps()


@pytest.mark.parametrize("custom", [False, True])
def test_codex_network_and_mount_use_the_same_profile(tmp_path, monkeypatch, custom):
    profile = tmp_path / ("custom-codex" if custom else ".codex")
    _write_codex_subscription_auth(profile)
    if custom:
        monkeypatch.setenv("CODEX_HOME", str(profile))
    runner = _codex_filtered_runner()
    hosts = {rule.host for rule in runner._configured_egress_rules({})}
    assert "chatgpt.com" in hosts
    assert "auth.openai.com" in hosts
    assert "api.openai.com" not in hosts
    monkeypatch.setattr(runner._egress, "docker_args", lambda: [])
    try:
        args = runner._build_base_docker_args()
        (mount,) = [arg for arg in args if ":/root/.codex/" in arg]
        source, target, mode = mount.split(":")
        assert (target, mode) == ("/root/.codex/auth.json", "ro")
        assert Path(source).read_bytes() == (profile / "auth.json").read_bytes()
    finally:
        runner.cleanup_credential_tmps()


def test_disabled_codex_mount_does_not_select_subscription_routes(tmp_path):
    _write_codex_subscription_auth(tmp_path / ".codex")
    runner = _codex_filtered_runner()
    runner.config.codex_auth = "none"
    hosts = {rule.host for rule in runner._configured_egress_rules({})}
    assert "api.openai.com" in hosts and "chatgpt.com" not in hosts
