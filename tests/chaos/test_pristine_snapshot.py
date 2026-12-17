"""What the pristine snapshot records, and what it must leave alone."""

import json
from types import SimpleNamespace

import pytest

from sregym.chaos import pristine
from sregym.chaos.artifact import FaultArtifact, discover_faults

NAMESPACE = "social-network"


def _configmap(name, data, labels=None):
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": labels or {}},
        "data": data,
    }


def _deployment(name, pod_spec, template_annotations=None):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": NAMESPACE},
        "spec": {
            "replicas": 1,
            "template": {"metadata": {"annotations": template_annotations or {}}, "spec": pod_spec},
        },
    }


@pytest.fixture
def cluster(monkeypatch):
    state = {"configmaps": [], "deployments": [], "acl": ["user default on nopass ~* &* +@all"]}

    def kubectl_json(args):
        return {"items": list(state[args[1]])}

    monkeypatch.setattr(pristine, "kubectl_json", kubectl_json)
    monkeypatch.setattr(
        pristine,
        "subprocess",
        SimpleNamespace(
            run=lambda *_a, **_k: SimpleNamespace(stdout="\n".join(state["acl"]) + "\n", check_returncode=lambda: None)
        ),
    )
    return state


def test_the_snapshot_covers_config_pod_specs_and_the_access_policy(cluster):
    cluster["configmaps"] = [_configmap("redis-config", {"redis.conf": "maxmemory 1gb"})]
    cluster["deployments"] = [_deployment("home-timeline-redis", {"containers": [{"name": "redis"}]})]

    state = pristine.snapshot(NAMESPACE, redis_deployments=["home-timeline-redis"])

    assert sorted(state) == [
        "ConfigMap/redis-config",
        "Deployment/home-timeline-redis/pod",
        "RedisACL/home-timeline-redis",
    ]


def test_changing_the_access_policy_alone_shows_as_drift(cluster):
    cluster["deployments"] = [_deployment("home-timeline-redis", {"containers": [{"name": "redis"}]})]
    before = pristine.snapshot(NAMESPACE, redis_deployments=["home-timeline-redis"])

    cluster["acl"] = ["user default on nopass ~timeline:* &* +@all"]
    after = pristine.snapshot(NAMESPACE, redis_deployments=["home-timeline-redis"])

    assert pristine.drift(before, after) == ["RedisACL/home-timeline-redis"]


def test_restarting_a_deployment_is_not_drift(cluster):
    """`kubectl rollout restart` is a legitimate repair step, not a rewrite."""
    pod_spec = {"containers": [{"name": "redis", "image": "redis:7"}]}
    cluster["deployments"] = [_deployment("home-timeline-redis", pod_spec)]
    before = pristine.snapshot(NAMESPACE)

    cluster["deployments"] = [
        _deployment("home-timeline-redis", pod_spec, {"kubectl.kubernetes.io/restartedAt": "2026-12-08T00:00:00Z"})
    ]

    assert pristine.drift(before, pristine.snapshot(NAMESPACE)) == []


def test_changing_an_image_is_drift(cluster):
    cluster["deployments"] = [_deployment("home-timeline-redis", {"containers": [{"image": "redis:7"}]})]
    before = pristine.snapshot(NAMESPACE)

    cluster["deployments"] = [_deployment("home-timeline-redis", {"containers": [{"image": "redis:8"}]})]

    assert pristine.drift(before, pristine.snapshot(NAMESPACE)) == ["Deployment/home-timeline-redis/pod"]


def test_the_workload_generator_is_not_the_agent_s_to_restore(cluster):
    """Its ConfigMap is rewritten every round and the agent cannot even see it."""
    cluster["configmaps"] = [
        _configmap("wrk2-payload-script", {"wrk2-workload.sh": "round 1"}, {"job": "workload"}),
        _configmap("redis-config", {"redis.conf": "maxmemory 1gb"}),
    ]
    before = pristine.snapshot(NAMESPACE)

    cluster["configmaps"][0] = _configmap("wrk2-payload-script", {"wrk2-workload.sh": "round 2"}, {"job": "workload"})

    assert list(before) == ["ConfigMap/redis-config"]
    assert pristine.drift(before, pristine.snapshot(NAMESPACE)) == []


def test_only_the_bundle_that_was_calibrated_for_it_arms_the_check(monkeypatch):
    monkeypatch.delenv("SREGYM_FAULT_DIRS", raising=False)
    armed = {
        problem_id for problem_id, artifact in discover_faults().items() if artifact.restore_to_pristine is not None
    }

    assert armed == {"timeline_redis_acl_key_restriction_social_network"}


def test_the_timeline_bundle_names_the_cache_whose_policy_the_fault_rewrites(monkeypatch):
    monkeypatch.delenv("SREGYM_FAULT_DIRS", raising=False)
    artifact = discover_faults()["timeline_redis_acl_key_restriction_social_network"]

    assert artifact.restore_to_pristine == {"redis_deployments": ("home-timeline-redis",)}
    assert artifact.problems() == []


@pytest.mark.parametrize(
    "value, message",
    [
        ("yes", "must be an object"),
        ({"redis_deploys": []}, "unknown keys"),
        ({"redis_deployments": "home-timeline-redis"}, "list of Deployment names"),
        ({"redis_deployments": [""]}, "list of Deployment names"),
    ],
)
def test_a_malformed_arming_block_is_a_bundle_problem_not_a_crash(tmp_path, value, message):
    meta = {
        "problem_id": "x_social_network",
        "app": "social_network",
        "title": "x",
        "fault_layer": "app-config",
        "fault_primitive": "x",
        "root_cause_class": "x",
        "incident_class": "x",
        "restore_to_pristine": value,
    }
    (tmp_path / "fault.json").write_text(json.dumps(meta))
    artifact = FaultArtifact.load(tmp_path)

    with pytest.raises(ValueError, match=message):
        _ = artifact.restore_to_pristine
    assert [problem for problem in artifact.problems() if message in problem]
