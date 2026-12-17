"""What the ported Incident Arena charts put into the cluster for the agent to read.

These assert on the chart templates in the ``SREGym-applications`` submodule,
which `helm` is not available here to render. Each one covers a string that
reaches the agent either as terminal output or as an object it can read.
"""

import re
from pathlib import Path

import pytest

from sregym.chaos.artifact import SUSPICIOUS
from sregym.service.agent_visibility_policy import HIDDEN_LABELS, HIDDEN_NAMESPACES, is_hidden_resource

APPS = ("frappe", "saleor", "slack-spine")
ROOT = Path(__file__).resolve().parents[3]
CHARTS = ROOT / "SREGym-applications"
# sregym/service/apps/<app>/values.yaml, where the harness sets the chart's values.
VALUES = {"frappe": "frappe", "saleor": "saleor", "slack-spine": "slack_spine"}


def _template(app: str, name: str) -> str:
    path = CHARTS / app / "chart" / "templates" / name
    if not path.is_file():
        pytest.skip(f"{path} is absent; the applications submodule is not checked out")
    return path.read_text()


def _configmap_script(text: str) -> str:
    """The ``disabled-command`` body, which is what the stub prints when run."""
    match = re.search(r"^  disabled-command: \|\n((?:    .*\n)+)", text, re.M)
    assert match, "the toolbox stub no longer has a disabled-command block"
    return match.group(1)


@pytest.mark.parametrize("app", APPS)
def test_the_disabled_toolbox_command_names_no_harness(app):
    """``submit_incident_report`` is on the agent's PATH, and it runs it.

    Whatever the stub prints goes straight into the agent's terminal, which
    makes it the most direct of these surfaces.
    """
    script = _configmap_script(_template(app, "sregym-toolbox.yaml"))

    assert "not available" in script
    assert not SUSPICIOUS.findall(script)


@pytest.mark.parametrize("app", APPS)
def test_the_grader_capability_secret_carries_the_hidden_loadgen_labels(app):
    """Every other loadgen object takes these labels; this Secret did not.

    Without them the agent lists a Secret called ``loadgen-grader-access`` in
    its own namespace, which names both the generator it must not see and the
    fact that something grades it.
    """
    template = _template(app, "grader-access.yaml")

    assert "loadgen-grader-access" in template
    assert "$.Values.sregym.loadgenLabels" in template


@pytest.mark.parametrize("app", APPS)
def test_the_labels_the_harness_supplies_are_ones_the_proxy_hides(app):
    import yaml

    values = yaml.safe_load((ROOT / "sregym/service/apps" / VALUES[app] / "values.yaml").read_text())
    labels = values["sregym"]["loadgenLabels"]
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "loadgen-grader-access", "namespace": app, "labels": labels},
        "type": "Opaque",
        "data": {"token": "dG9rZW4="},
    }

    assert labels, "the harness supplies no loadgen labels, so this test proves nothing"
    assert is_hidden_resource(secret, HIDDEN_NAMESPACES, HIDDEN_LABELS)
