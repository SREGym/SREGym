"""Manifests of the GitLab team-mail application (no cluster calls)."""

import re

import pytest

from sregym.service.agent_visibility_policy import HIDDEN_LABELS
from sregym.service.apps.gitlab.team_mail import GitLabTeamMailApplication

# These tests build the app objects; no cluster is needed.
pytestmark = pytest.mark.usefixtures("offline_kubectl")


def hidden(document):
    labels = document["metadata"].get("labels") or {}
    return any(labels.get(key) in values for key, values in HIDDEN_LABELS.items())


def by_name(documents):
    return {(d["kind"], d["metadata"]["name"]): d for d in documents}


def test_provider_and_release_bot_are_hidden_but_their_services_are_not():
    app = GitLabTeamMailApplication()
    docs = by_name(app.render())
    for key in (
        ("Deployment", "notification-mailbox"),
        ("Deployment", "release-bot"),
        ("ConfigMap", "notification-provider-runtime"),
        ("ConfigMap", "release-bot-runtime"),
        ("PersistentVolumeClaim", "notification-mailbox"),
    ):
        assert hidden(docs[key]), key
    for name in ("notification-mailbox", "release-bot"):
        assert docs[("Deployment", name)]["spec"]["template"]["metadata"]["labels"]["network-access"] == "restricted"
        assert not hidden(docs[("Service", name)])
    assert not hidden(docs[("Deployment", "gitlab-ce")])
    assert docs[("Deployment", "gitlab-ce")]["spec"]["strategy"]["type"] == "Recreate"
    assert "terminationGracePeriodSeconds" not in docs[("Deployment", "gitlab-ce")]["spec"]["template"]["spec"]


def test_monitor_is_visible_and_reads_the_audit():
    app = GitLabTeamMailApplication()
    docs = by_name(app.monitor_documents())
    monitor = docs[("Deployment", "delivery-monitor")]
    assert not hidden(monitor) and not hidden(docs[("ConfigMap", "delivery-monitor")])
    assert "notification-mailbox:8080" in docs[("ConfigMap", "delivery-monitor")]["data"]["delivery_monitor.py"]


def test_gitlab_mails_the_provider():
    config = GitLabTeamMailApplication().omnibus_config()
    assert "gitlab_rails['smtp_address'] = 'notification-mailbox'" in config
    assert "gitlab_rails['smtp_enable'] = true" in config
    assert "shutdown_timeout" not in config


def test_visible_text_does_not_name_the_mechanism():
    app = GitLabTeamMailApplication()
    visible = [app.get_app_json()["Desc"]]
    visible += [d["data"]["delivery_monitor.py"] for d in app.monitor_documents() if d["kind"] == "ConfigMap"]
    for text in visible:
        assert not re.search(r"lease|working[ :]queue|reliable|SIGKILL|grace|preStop|requeue|orphan|strand", text, re.I)


@pytest.mark.parametrize("page,valid", [({"items": [], "next": None}, True), ({"items": None, "next": None}, False)])
def test_audit_healthcheck_reads_the_documented_endpoint_from_the_monitor(monkeypatch, page, valid):
    import contextlib
    import io
    import json
    import urllib.request

    app = GitLabTeamMailApplication()

    def urlopen(url, timeout):
        assert url == "http://notification-mailbox:8080/messages" and timeout == 20
        return io.BytesIO(json.dumps(page).encode())

    def command(*args, timeout):
        assert args[:-1] == ("exec", "deployment/delivery-monitor", "--", "python", "-c")
        assert timeout == 30
        with contextlib.redirect_stdout(io.StringIO()) as output:
            exec(args[-1], {})
        return output.getvalue()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(app, "command", command)
    if valid:
        app.check_delivery_audit()
    else:
        with pytest.raises(ValueError, match="Invalid delivery audit"):
            app.check_delivery_audit()
