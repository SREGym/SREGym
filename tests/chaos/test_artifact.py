import json
import os
import stat
import sys
from unittest.mock import Mock

import pytest

from sregym.chaos.artifact import FaultArtifact, discover_faults

META = {
    "problem_id": "stale_rate_cache_hotel_reservation",
    "app": "hotel_reservation",
    "title": "Stale rate cache entries",
    "fault_layer": "data",
    "fault_primitive": "memcached poisoning",
    "root_cause_class": "stale-cache",
    "incident_class": "cache inconsistency",
}


@pytest.fixture(autouse=True)
def _workdir(tmp_path, monkeypatch):
    monkeypatch.setenv("SREGYM_FAULT_WORKDIR", str(tmp_path / "work"))
    monkeypatch.delenv("SREGYM_FAULT_DIRS", raising=False)


def make(tmp_path, name="a1", meta=META, inject="kubectl -n $NAMESPACE rollout restart deploy/rate\n"):
    path = tmp_path / name
    path.mkdir()
    (path / "fault.json").write_text(json.dumps(meta))
    (path / "inject.sh").write_text(inject)
    (path / "recover.sh").write_text("true\n")
    (path / "mitigate.sh").write_text("true\n")
    return path


def test_valid_artifact(tmp_path):
    artifact = FaultArtifact.load(make(tmp_path))
    assert artifact.problems() == []
    assert artifact.leak_findings() == []
    assert artifact.problem_id == "stale_rate_cache_hotel_reservation"
    assert artifact.diagnosis is None


def test_diagnosis_metadata(tmp_path):
    diagnosis = {"component": "deployment/rate", "description": "A publisher restores stale rate cache records."}
    artifact = FaultArtifact.load(make(tmp_path, meta={**META, "diagnosis": diagnosis}))
    assert artifact.problems() == []
    assert artifact.diagnosis == diagnosis


@pytest.mark.parametrize("value", [None, "rate", [], 42])
def test_diagnosis_requires_an_object(tmp_path, value):
    artifact = FaultArtifact.load(make(tmp_path, meta={**META, "diagnosis": value}))
    assert "diagnosis must contain component and description strings" in artifact.problems()
    with pytest.raises(ValueError, match="diagnosis must contain"):
        _ = artifact.diagnosis


@pytest.mark.parametrize("field", ["component", "description"])
@pytest.mark.parametrize("value", [None, "", " \n", 42, [], {}])
def test_diagnosis_fields_require_nonempty_strings(tmp_path, field, value):
    diagnosis = {"component": "deployment/rate", "description": "A publisher restores stale rate cache records."}
    diagnosis[field] = value
    artifact = FaultArtifact.load(make(tmp_path, meta={**META, "diagnosis": diagnosis}))
    assert f"diagnosis.{field} must be a nonempty string" in artifact.problems()


def test_problem_id_does_not_depend_on_directory_name(tmp_path):
    path = make(tmp_path)
    problem_id = FaultArtifact.load(path).problem_id
    moved = path.rename(tmp_path / "renamed_bundle")
    assert FaultArtifact.load(moved).problem_id == problem_id


@pytest.mark.parametrize(
    "value", [None, "", 123, True, "123_rate", "RateCache", "rate-cache", "../cache", "rate__cache"]
)
def test_problem_id_requires_a_lowercase_snake_case_name(tmp_path, value):
    artifact = FaultArtifact.load(make(tmp_path, meta={**META, "problem_id": value}))
    assert any("problem_id" in issue for issue in artifact.problems())
    with pytest.raises(ValueError, match="problem_id must be a lowercase snake_case name"):
        _ = artifact.problem_id


@pytest.mark.parametrize("value", [-1, True, "360", 3.5])
def test_invalid_recurrence_bound_is_reported(tmp_path, value):
    artifact = FaultArtifact.load(make(tmp_path, meta={**META, "recurrence_bound_s": value}))
    assert "recurrence_bound_s must be a nonnegative integer" in artifact.problems()


def test_missing_fields_and_scripts(tmp_path):
    path = make(tmp_path, meta={"app": "astronomy_shop"})
    (path / "mitigate.sh").unlink()
    problems = FaultArtifact.load(path).problems()
    assert "missing mitigate.sh" in problems
    assert any("unsupported app" in p for p in problems)
    assert any("fault_layer" in p for p in problems)


def test_leaks_ignore_comments(tmp_path):
    inject = "# inject the fault\nkubectl -n $NAMESPACE label deploy/rate chaos=on\n"
    findings = FaultArtifact.load(make(tmp_path, inject=inject)).leak_findings()
    assert len(findings) == 1 and "inject.sh:2" in findings[0]


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_workspace_is_unreadable_to_everyone_but_its_owner(tmp_path):
    """The agent shares this filesystem, and the copy holds the reference repair."""
    path = make(tmp_path)
    (path / "mitigate.sh").chmod(0o755)
    (path / "fault.json").chmod(0o644)
    (path / "state").mkdir()
    (path / "state" / "original.json").write_text("{}")
    (path / "state" / "original.json").chmod(0o644)
    path.chmod(0o755)

    workspace = FaultArtifact.load(path).workspace()

    assert mode(workspace.path) == 0o700, "copytree's copystat restores the source directory's mode"
    for copied in workspace.path.rglob("*"):
        assert mode(copied) == (0o700 if copied.is_dir() else 0o600), copied


def test_workspace_root_is_private_even_when_an_earlier_run_left_it_open(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    root.chmod(0o755)
    FaultArtifact.load(make(tmp_path)).workspace()
    assert mode(root) == 0o700


def test_workspace_directory_name_does_not_name_the_bundle(tmp_path):
    """A listing of the root must not hand over the mechanism the bundle is named for."""
    path = make(tmp_path, "timeline_redis_acl_key_restriction")
    workspace = FaultArtifact.load(path).workspace()
    assert path.name not in str(workspace.path)


def test_run_passes_namespace(tmp_path):
    path = make(tmp_path, inject='echo "ns=$NAMESPACE dir=$ARTIFACT_DIR"\n')
    workspace = FaultArtifact.load(path).workspace()
    result = workspace.run("inject.sh", "hotel")
    assert result.returncode == 0 and f"ns=hotel dir={workspace.path}" in result.stdout


def test_scripts_can_keep_state(tmp_path):
    path = make(tmp_path, "s1", inject='echo saved > "$ARTIFACT_DIR/state"\n')
    (path / "recover.sh").write_text('cat "$ARTIFACT_DIR/state"\n')
    path.chmod(0o555)
    workspace = FaultArtifact.load(path).workspace()
    assert workspace.run("inject.sh", "ns").returncode == 0
    assert workspace.run("recover.sh", "ns").stdout.strip() == "saved"
    workspace.close()
    assert not workspace.path.exists()
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("problem_id", "snapshot_path", "snapshot"),
    [
        ("profile_cache_invalid_json_hotel_reservation", "profile-cache.json", {}),
        ("profile_cache_unresolved_json_references_hotel_reservation", "state/profile-cache.json", []),
    ],
)
def test_profile_cache_lifecycle_uses_the_cache_client(tmp_path, monkeypatch, problem_id, snapshot_path, snapshot):
    """Execute all three scripts with frontend-to-cache maintenance forbidden."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "kubectl-calls.jsonl"
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(
        f"#!{sys.executable}\n"
        """import json, os, sys
args = sys.argv[1:]
with open(os.environ['KUBECTL_CALL_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
assert args[:2] == ['-n', 'hotel-reservation']
args = args[2:]
if args[0] == 'rollout' or args[:2] == ['delete', 'pod']:
    pass
elif args[:2] == ['get', 'deployment']:
    print('deployment-uid')
elif args[:2] == ['get', 'pods']:
    print(json.dumps({'items': []}))
elif args[:2] == ['get', 'service']:
    print(json.dumps({'spec': {'clusterIP': '10.0.0.1'}}))
elif args[0] == 'exec':
    target = args[2] if args[1] == '-i' else args[1]
    command = args[args.index('--') + 1:]
    if command[0] == 'python3':
        assert target == 'deployment/profile', 'maintenance must use the permitted cache client'
        print(os.environ['CACHE_SNAPSHOT'])
    elif target == 'deployment/mongodb-profile' and command[0] == 'mongo':
        print('["1", "2"]')
else:
    raise AssertionError(args)
"""
    )
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("KUBECTL_CALL_LOG", str(calls))
    monkeypatch.setenv("CACHE_SNAPSHOT", json.dumps(snapshot))
    workspace = discover_faults()[problem_id].workspace()

    for script in ("inject.sh", "mitigate.sh", "recover.sh"):
        result = workspace.run(script, "hotel-reservation")
        assert result.returncode == 0, result.stderr

    maintenance = [json.loads(line) for line in calls.read_text().splitlines() if '"python3"' in line]
    # Snapshot once, invalidate during mitigation and recovery, then restore.
    assert len(maintenance) == 4
    assert all("deployment/profile" in call for call in maintenance)
    assert json.loads((workspace.path / snapshot_path).read_text()) == snapshot


def test_wiredtiger_lifecycle_uses_the_profile_cache_client(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "kubectl-calls.jsonl"
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(
        f"#!{sys.executable}\n"
        """import json, os, sys
args = sys.argv[1:]
with open(os.environ['KUBECTL_CALL_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
namespace = args.index('-n')
assert args[namespace + 1] == 'hotel-reservation'
del args[namespace:namespace + 2]
if args[:2] == ['get', 'pods']:
    print(json.dumps({'items': []}))
elif args[0] == 'exec':
    target = args[2] if args[1] == '-i' else args[1]
    command = args[args.index('--') + 1:]
    if command[0] == 'python3':
        assert target == 'deploy/profile', 'cache maintenance must use profile'
    elif 'getParameter:1' in command[-1]:
        print(json.dumps({'wiredTigerEngineRuntimeConfig': 'eviction_target=75,eviction_trigger=90'}))
elif args[:2] == ['delete', 'pod'] or args[0] == 'wait':
    pass
else:
    raise AssertionError(args)
"""
    )
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("KUBECTL_CALL_LOG", str(calls))
    workspace = discover_faults()["profile_mongodb_eviction_unit_mismatch_hotel_reservation"].workspace()
    for script in ("inject.sh", "mitigate.sh", "recover.sh"):
        result = workspace.run(script, "hotel-reservation")
        assert result.returncode == 0, result.stderr

    maintenance = [json.loads(line) for line in calls.read_text().splitlines() if '"python3"' in line]
    assert len(maintenance) == 3
    assert all("deploy/profile" in call for call in maintenance)
    assert json.loads((workspace.path / "original-runtime.json").read_text()) == {
        "wiredTigerEngineRuntimeConfig": "eviction_target=75,eviction_trigger=90"
    }


def test_run_preserves_explicit_kubeconfig(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".kube").mkdir(parents=True)
    (home / ".kube/config").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KUBECONFIG", "/selected/config:/selected/overlay")
    artifact = FaultArtifact.load(make(tmp_path, inject='printf "%s" "$KUBECONFIG"'))
    # Verify the application's forwarding before the test guard sanitizes a
    # real child environment. This test does not need to launch a process.
    run = Mock()
    monkeypatch.setattr("sregym.chaos.artifact.subprocess.run", run)
    artifact.workspace().run("inject.sh", "hotel")
    assert run.call_args.kwargs["env"]["KUBECONFIG"] == "/selected/config:/selected/overlay"


def test_run_keeps_kubectl_default_selection(tmp_path, monkeypatch):
    monkeypatch.delenv("KUBECONFIG", raising=False)
    artifact = FaultArtifact.load(make(tmp_path, inject='printf "%s" "${KUBECONFIG-unset}"'))
    run = Mock()
    monkeypatch.setattr("sregym.chaos.artifact.subprocess.run", run)
    artifact.workspace().run("inject.sh", "hotel")
    assert "KUBECONFIG" not in run.call_args.kwargs["env"]


def test_attempts_copy_current_source_without_sharing_state(tmp_path):
    path = make(tmp_path, inject='echo old; touch "$ARTIFACT_DIR/state"')
    artifact = FaultArtifact.load(path)
    first = artifact.workspace()
    assert first.run("inject.sh", "ns").stdout.strip() == "old"
    (path / "inject.sh").write_text('echo new; test ! -e "$ARTIFACT_DIR/state"')
    second = artifact.workspace()

    assert first.path != second.path
    assert second.run("inject.sh", "ns").stdout.strip() == "new"
    assert second.run("inject.sh", "ns").returncode == 0
    assert (first.path / "state").exists()


def test_equal_names_in_different_roots_do_not_share_scripts(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    left.mkdir()
    right.mkdir()
    first = FaultArtifact.load(make(left, inject="echo left")).workspace()
    second = FaultArtifact.load(make(right, inject="echo right")).workspace()
    assert first.path != second.path
    assert second.run("inject.sh", "ns").stdout.strip() == "right"


def test_failed_recovery_retains_workspace(tmp_path):
    from sregym.conductor.problems.slo_problem import SLOProblem

    path = make(tmp_path, inject='echo saved > "$ARTIFACT_DIR/state"')
    (path / "recover.sh").write_text("exit 1")
    problem = SLOProblem.__new__(SLOProblem)
    problem.namespace = "ns"
    problem.fault_injected = True
    problem.workspace = FaultArtifact.load(path).workspace()
    problem.workspace.run("inject.sh", "ns")

    with pytest.raises(RuntimeError, match="recover.sh failed"):
        problem.recover_fault()
    assert problem.fault_injected
    assert (problem.workspace.path / "state").read_text().strip() == "saved"


def test_successful_recovery_removes_only_its_attempt_workspace(tmp_path):
    from sregym.conductor.problems.slo_problem import SLOProblem

    artifact = FaultArtifact.load(make(tmp_path))
    other = artifact.workspace()
    workspace = artifact.workspace()
    problem = SLOProblem.__new__(SLOProblem)
    problem.namespace = "ns"
    problem.workspace = workspace
    problem.fault_injected = True

    problem.recover_fault()
    assert problem.workspace is None
    assert not problem.fault_injected
    assert not workspace.path.exists()
    assert other.path.exists()
    problem.recover_fault()  # Cleanup is safe after a successful earlier recovery.


def test_recovery_before_injection_does_not_create_workspace():
    from sregym.conductor.problems.slo_problem import SLOProblem

    problem = SLOProblem.__new__(SLOProblem)
    problem.workspace = None
    problem.recover_fault()
    assert problem.workspace is None
    assert not problem.fault_injected


def test_discover_extra_roots(tmp_path, monkeypatch):
    make(tmp_path, "b2")
    monkeypatch.setenv("SREGYM_FAULT_DIRS", str(tmp_path))
    assert "stale_rate_cache_hotel_reservation" in discover_faults()


def test_discover_nested_app_bundles(tmp_path, monkeypatch):
    root = tmp_path / "apps"
    app = root / "hotel_reservation"
    app.mkdir(parents=True)
    path = make(app)
    monkeypatch.setattr("sregym.chaos.artifact.BUILTIN_FAULT_ROOT", root)
    assert discover_faults()[META["problem_id"]].path == path


def test_duplicate_problem_ids_are_rejected(tmp_path, monkeypatch):
    make(tmp_path, "first")
    make(tmp_path, "second")
    monkeypatch.setattr("sregym.chaos.artifact.BUILTIN_FAULT_ROOT", tmp_path)
    with pytest.raises(ValueError, match="Duplicate problem ID"):
        discover_faults()


def test_extra_roots_cannot_shadow_builtin_ids(tmp_path, monkeypatch):
    builtin, extra = tmp_path / "builtin", tmp_path / "extra"
    builtin.mkdir()
    extra.mkdir()
    make(builtin)
    make(extra)
    monkeypatch.setattr("sregym.chaos.artifact.BUILTIN_FAULT_ROOT", builtin)
    monkeypatch.setenv("SREGYM_FAULT_DIRS", str(extra))
    with pytest.raises(ValueError, match="Duplicate problem ID"):
        discover_faults()


def test_invalid_metadata_is_not_silently_omitted(tmp_path, monkeypatch):
    path = make(tmp_path)
    (path / "fault.json").write_text("{invalid")
    monkeypatch.setattr("sregym.chaos.artifact.BUILTIN_FAULT_ROOT", tmp_path)
    with pytest.raises(json.JSONDecodeError):
        discover_faults()


def test_notes_are_not_linted(tmp_path):
    path = make(tmp_path)
    (path / "validation.json").write_text('{"first_injection_checks": []}')
    (path / "design.md").write_text("The fault is injected into rate.")
    (path / "cm.yaml").write_text("metadata:\n  name: fault-config\n")
    findings = FaultArtifact.load(path).leak_findings()
    assert findings == ["cm.yaml:2: name: fault-config"]


def test_default_is_not_a_leak(tmp_path):
    inject = 'kubectl -n $NAMESPACE patch cm cfg -p "{\\"data\\":{\\"default\\":\\"1\\"}}"\n'
    assert FaultArtifact.load(make(tmp_path, inject=inject)).leak_findings() == []


def test_protected_strings_walk():
    from sregym.chaos.protected import _strings

    found = dict(_strings({"metadata": {"labels": {"chaos-run": "1"}}, "spec": {"args": ["--mode=default"]}}))
    assert ".metadata.labels.chaos-run" in found and found[".spec.args[0]"] == "--mode=default"
