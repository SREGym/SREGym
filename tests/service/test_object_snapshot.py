"""The baseline restores the contents of shared objects, not only their names."""

import copy
import json
from types import SimpleNamespace

import pytest
from kubernetes.client.rest import ApiException

from sregym.service.cluster_state import _is_preserved_object
from sregym.service.object_snapshot import ObjectSnapshotter


class FakeApi:
    """Store objects by URL and answer the requests the snapshotter makes."""

    def __init__(self):
        self.store = {}
        self.immutable = set()
        self.failures = {}  # method -> number of requests still to fail
        self.calls = []

    def add(self, collection, name, owned=False, **content):
        metadata = {"name": name, "uid": "u", "resourceVersion": "1", **content.pop("metadata", {})}
        if owned:
            metadata["ownerReferences"] = [{"kind": "Owner"}]
        self.store[f"{collection}/{name}"] = {"metadata": metadata, **content}

    def call_api(self, path, method, body=None, **_):
        if method != "GET":
            self.calls.append((method, path))
        if self.failures.get(method):
            self.failures[method] -= 1
            raise ApiException(status=503)
        if method == "GET" and path not in self.store:
            items = [item for key, item in self.store.items() if key.rpartition("/")[0] == path]
            return SimpleNamespace(data=json.dumps({"items": items}))
        if method == "POST":
            path = f"{path}/{body['metadata']['name']}"
        elif path not in self.store:
            raise ApiException(status=404)
        if method == "PUT" and path in self.immutable:
            raise ApiException(status=422)
        if method in ("POST", "PUT"):
            self.store[path] = copy.deepcopy(body)
        elif method == "DELETE":
            del self.store[path]
        return SimpleNamespace(data=json.dumps(self.store.get(path, {})))


KUBE_SYSTEM = "/api/v1/namespaces/kube-system"
DEFAULT = "/api/v1/namespaces/default"
APPS = "/apis/apps/v1/namespaces/kube-system"
RBAC = "/apis/rbac.authorization.k8s.io/v1"
PRIORITY = "/apis/scheduling.k8s.io/v1/priorityclasses"
STORAGE = "/apis/storage.k8s.io/v1/storageclasses"


def _workload(config_map=None):
    volumes = [{"name": "config", "configMap": {"name": config_map}}] if config_map else []
    return {"replicas": 2, "template": {"metadata": {}, "spec": {"containers": [{"name": "c"}], "volumes": volumes}}}


@pytest.fixture
def api():
    api = FakeApi()
    api.add(f"{KUBE_SYSTEM}/configmaps", "kube-proxy", data={"config.conf": "a"})
    api.add(f"{APPS}/deployments", "coredns", spec=_workload(), status={"replicas": 2})
    api.add(f"{APPS}/daemonsets", "kube-proxy", spec=_workload("kube-proxy"))
    api.add(f"{RBAC}/clusterroles", "existing", rules=[{"verbs": ["get"]}])
    api.add(STORAGE, "standard", provisioner="local")
    api.add(PRIORITY, "existing", value=5)
    api.add(f"{KUBE_SYSTEM}/secrets", "token", data={"password": "c2VjcmV0"})
    return api


@pytest.fixture
def snapshotter(api):
    return ObjectSnapshotter(_is_preserved_object, api_client=api)


def _restored(snapshotter, baseline):
    snapshotter.restore(baseline)
    return snapshotter.differences(baseline) == []


def test_untouched_cluster_has_no_differences(snapshotter):
    baseline = json.loads(json.dumps(snapshotter.capture()))
    assert snapshotter.differences(baseline) == []


def test_edits_deletions_and_additions_are_undone(api, snapshotter):
    baseline = snapshotter.capture()
    api.store[f"{APPS}/deployments/coredns"]["spec"]["replicas"] = 1
    api.store[f"{RBAC}/clusterroles/existing"]["rules"] = [{"verbs": ["*"]}]
    del api.store[f"{STORAGE}/standard"]
    api.add(PRIORITY, "agent", value=1, globalDefault=True)
    api.add(f"{DEFAULT}/pods", "debug", spec={})
    api.add(f"{DEFAULT}/configmaps", "notes", data={"answer": "x"})
    api.add(f"{DEFAULT}/secrets", "notes", data={})
    api.add("/api/v1/namespaces/kube-public/configmaps", "notes", data={})

    assert _restored(snapshotter, baseline)
    assert api.store[f"{APPS}/deployments/coredns"]["spec"]["replicas"] == 2
    assert api.store[f"{STORAGE}/standard"]["provisioner"] == "local"


def test_controller_bookkeeping_and_owned_objects_are_not_differences(api, snapshotter):
    api.add(f"{RBAC}/clusterroles", "view", aggregationRule={"clusterRoleSelectors": []}, rules=[])
    baseline = snapshotter.capture()
    api.store[f"{RBAC}/clusterroles/view"]["rules"] = [{"verbs": ["get"]}]
    api.store[f"{APPS}/deployments/coredns"]["status"] = {"replicas": 1}
    deployment = api.store[f"{APPS}/deployments/coredns"]
    deployment["metadata"].update(resourceVersion="9", annotations={"deployment.kubernetes.io/revision": "2"})
    deployment["spec"]["template"]["metadata"]["annotations"] = {"kubectl.kubernetes.io/restartedAt": "now"}
    api.add(f"{KUBE_SYSTEM}/pods", "coredns-abc", owned=True, spec={})

    assert snapshotter.differences(baseline) == []


def test_infrastructure_installed_after_the_capture_is_kept(api, snapshotter):
    baseline = snapshotter.capture()
    api.add(f"{APPS}/deployments", "metrics-server", spec=_workload())
    api.add(f"{KUBE_SYSTEM}/serviceaccounts", "metrics-server")
    api.add(STORAGE, "openebs-hostpath", provisioner="openebs")
    api.add(f"{RBAC}/clusterroles", "chaos-mesh-manager", rules=[])

    assert snapshotter.differences(baseline) == []


def test_immutable_object_is_recreated(api, snapshotter):
    baseline = snapshotter.capture()
    api.store[f"{PRIORITY}/existing"]["value"] = 9
    api.immutable.add(f"{PRIORITY}/existing")

    assert _restored(snapshotter, baseline)
    assert [method for method, _ in api.calls] == ["PUT", "DELETE", "POST"]


def test_restoring_a_config_map_restarts_only_the_workloads_that_mount_it(api, snapshotter):
    baseline = snapshotter.capture()
    api.store[f"{KUBE_SYSTEM}/configmaps/kube-proxy"]["data"] = {"config.conf": "agent"}

    snapshotter.restore(baseline)

    assert [path for method, path in api.calls if method == "PATCH"] == [f"{APPS}/daemonsets/kube-proxy"]


def test_secret_contents_are_never_saved_and_an_expired_secret_is_not_an_error(api, snapshotter):
    baseline = snapshotter.capture()
    assert baseline["Secret"] == {"kube-system/token": None}
    del api.store[f"{KUBE_SYSTEM}/secrets/token"]

    assert snapshotter.differences(baseline) == []


def test_a_failed_read_raises_instead_of_looking_empty(api, snapshotter, monkeypatch):
    def fail(*_args, **_kwargs):
        raise ApiException(status=503)

    monkeypatch.setattr(api, "call_api", fail)
    with pytest.raises(ApiException):
        snapshotter.capture()


@pytest.mark.parametrize(
    ("collection", "name"),
    [
        (f"{DEFAULT}/configmaps", "chaos-mesh-notes"),
        (f"{DEFAULT}/configmaps", "metrics-server"),
        ("/apis/apps/v1/namespaces/default/deployments", "metrics-server"),
        (PRIORITY, "chaos-mesh"),
    ],
)
def test_infrastructure_names_do_not_hide_unrelated_leftovers(api, snapshotter, collection, name):
    baseline = snapshotter.capture()
    api.add(collection, name, spec=_workload())

    assert _restored(snapshotter, baseline)
    assert f"{collection}/{name}" not in api.store


def test_recreating_a_deleted_config_map_restarts_its_users(api, snapshotter):
    baseline = snapshotter.capture()
    del api.store[f"{KUBE_SYSTEM}/configmaps/kube-proxy"]

    assert _restored(snapshotter, baseline)
    assert [path for method, path in api.calls if method == "PATCH"] == [f"{APPS}/daemonsets/kube-proxy"]


def test_a_failed_restart_is_a_difference_until_a_retry_succeeds(api, snapshotter):
    baseline = snapshotter.capture()
    api.store[f"{KUBE_SYSTEM}/configmaps/kube-proxy"]["data"] = {"config.conf": "agent"}
    api.failures["PATCH"] = 1

    snapshotter.restore(baseline)
    assert snapshotter.differences(baseline) == [("restart users of", "ConfigMap", "kube-system/kube-proxy")]

    assert _restored(snapshotter, baseline)
    assert [method for method, _ in api.calls].count("PATCH") == 2
