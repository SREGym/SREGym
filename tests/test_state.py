"""Harness state is unreadable to the agent that shares the Harbor container.

The agent runs as an unprivileged user on the same filesystem as the backend.
Injector recovery snapshots and oracle incident ledgers hold the repair itself,
so neither the directory nor the files may be readable by anyone else, and the
file names must not be listable either.
"""

import json
import re
import stat
import tempfile
from pathlib import Path

import pytest

from sregym import state
from sregym.harbor import protocol


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def default_location(tmp_path, monkeypatch):
    """Neither an override nor a Harbor root, so the fallback is exercised."""
    monkeypatch.delenv("SREGYM_PROBLEM_STATE_DIR", raising=False)
    monkeypatch.setattr(state, "HARBOR_ROOT", tmp_path / "absent")
    # The fallback is the harness user's own cache directory, never /tmp.
    monkeypatch.setattr(state, "CACHE_DIR", tmp_path / "cache_dir")
    return tmp_path / "cache_dir"


def test_the_fallback_is_a_private_directory_of_its_own(default_location):
    assert state.state_dir() == default_location
    assert mode(default_location) == 0o700


def test_the_fallback_is_never_under_tmp(monkeypatch):
    """``/tmp``'s sticky bit stops deletion, not reading.

    A path an unprivileged user can reach is one they can pre-create, watch, or
    (under the native runner, which does not reproduce Harbor's isolation) just
    read. 0700 on the directory is the last line, not the only one.
    """
    monkeypatch.delenv("SREGYM_PROBLEM_STATE_DIR", raising=False)
    # Asserted on the configured location rather than by calling state_dir(),
    # which would create and chmod the real directory as a side effect.
    assert not str(state.CACHE_DIR).startswith(tempfile.gettempdir())
    assert "tmp" not in state.CACHE_DIR.parts


def test_the_harbor_root_is_the_one_the_task_image_creates():
    """start.sh and the backend must agree on it; neither imports the other."""
    assert Path(protocol.BACKEND_OUTPUT_DIR) == state.HARBOR_ROOT


def test_the_harbor_root_is_preferred_when_it_exists(tmp_path, monkeypatch):
    harbor = tmp_path / "sregym-harbor"
    harbor.mkdir(mode=0o700)
    monkeypatch.delenv("SREGYM_PROBLEM_STATE_DIR", raising=False)
    monkeypatch.setattr(state, "HARBOR_ROOT", harbor)
    assert state.state_dir() == harbor / "state"
    assert mode(harbor / "state") == 0o700


def test_a_directory_an_earlier_run_left_open_is_tightened(default_location):
    default_location.mkdir(parents=True)
    default_location.chmod(0o755)
    assert mode(state.state_dir()) == 0o700


def test_state_files_are_readable_only_by_the_harness(default_location):
    path = state.state_path("sregym-ns-incident.json")
    state.write_state(path, json.dumps({"expected_refunded": "20.00"}))

    assert path.parent == default_location
    assert mode(path) == 0o600
    # Control: the harness still reads back exactly what it wrote.
    assert json.loads(path.read_text()) == {"expected_refunded": "20.00"}


def test_a_file_an_earlier_run_left_open_is_tightened(default_location):
    path = state.state_path("sregym-ns-incident.json")
    path.write_text("stale")
    path.chmod(0o644)
    state.write_state(path, "fresh")
    assert mode(path) == 0o600 and path.read_text() == "fresh"


def test_write_state_creates_its_own_private_parent(tmp_path, monkeypatch):
    """A caller that overrides its own state path still gets a private file.

    ``write_state`` used to open the file without ensuring the parent existed,
    so it worked only for paths that had been through ``state_dir()``.
    """
    monkeypatch.setenv("SREGYM_PROBLEM_STATE_DIR", str(tmp_path / "override"))
    path = tmp_path / "elsewhere" / "snapshot.json"
    state.write_state(path, "{}")
    assert mode(path) == 0o600 and mode(path.parent) == 0o700


def test_an_injector_recovery_snapshot_lands_in_the_private_directory(default_location):
    """The eviction target names the node a recovery must put back."""
    from sregym.conductor.problems.apps.slack_spine.resources import KubeletEvictionThresholdMisconfigSlack

    problem = KubeletEvictionThresholdMisconfigSlack.__new__(KubeletEvictionThresholdMisconfigSlack)
    problem.namespace = "slack-spine"

    path = problem._state_path()
    state.write_state(path, "worker-2")

    assert path.parent == default_location
    assert mode(path) == 0o600 and mode(path.parent) == 0o700
    # Control: the problem's own recovery still reads back the node it chose.
    assert path.read_text().strip() == "worker-2"


# A Python expression that builds a path rooted at the system temporary
# directory, as distinct from a shell string naming a path inside a pod.
WORLD_READABLE_ROOT = re.compile(
    r"""Path\(\s*f?["']/tmp"""  # Path("/tmp") / ..., Path(f"/tmp/...")
    r"""|gettempdir\(\)"""  # Path(tempfile.gettempdir()) / ...
    r"""|\w*(?:path|file|dir)\w*\s*=\s*f?["']/tmp/""",  # some_path = f"/tmp/..."
    re.IGNORECASE,
)
# sregym/state.py owns the fallback; sregym/chaos/artifact.py sets 0700 on its
# own workspace root, which holds no state of its own.
ALLOWED = {"sregym/state.py", "sregym/chaos/artifact.py"}


def in_a_fault_bundle(module: Path) -> bool:
    """Bundle files are copied into the 0700 workspace, and some run inside a pod."""
    return any(parent.joinpath("fault.json").is_file() for parent in module.parents)


def test_no_module_builds_harness_state_under_a_world_readable_directory():
    """Recovery snapshots and incident ledgers are the repair; /tmp is readable by the agent."""
    root = Path(__file__).resolve().parent.parent
    found = []
    for module in sorted((root / "sregym").rglob("*.py")):
        relative = module.relative_to(root).as_posix()
        if relative in ALLOWED or in_a_fault_bundle(module):
            continue
        for number, line in enumerate(module.read_text().splitlines(), 1):
            if WORLD_READABLE_ROOT.search(line):
                found.append(f"{relative}:{number}: {line.strip()}")
    assert found == [], "Build these with sregym.state.state_path():\n" + "\n".join(found)
