"""Private on-disk state for injectors and oracles.

Under Harbor the graded agent is an unprivileged user on the same filesystem as
the harness: ``sregym/harbor/task-template/task.toml`` runs ``[agent]`` as
``agent`` and ``[verifier]`` in ``environment_mode = "shared"``. Mode 700 on
``/opt/sregym``, ``/etc/sregym`` and ``/root`` seals the problem classes, the
oracles and the cluster credentials. It covers nothing the harness writes
elsewhere, and ``/tmp``'s sticky bit stops deletion, not reading.

Injector recovery snapshots are the repaired state the agent is asked to
reconstruct, and oracle incident ledgers are the graded facts. Their file names
alone name the fault. Both belong under a directory only the harness user can
enter, which is what :func:`state_dir` returns and every state path is built
from. The Harbor run's own logs already sit under ``/sregym-harbor``, which
``docker/harbor/start.sh`` creates mode 700, so an operator reading a failed
run loses nothing by this.

``SREGYM_PROBLEM_STATE_DIR`` overrides the location, for tests and for an
operator who wants state on a particular volume. The mode is not negotiable
either way.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from sregym.paths import CACHE_DIR

# Created mode 700 by docker/harbor/start.sh, and the Harbor run's own output.
HARBOR_ROOT = Path("/sregym-harbor")


def _private(path: Path) -> Path:
    """Return ``path`` as a directory only its owner can enter."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkdir's mode applies only to a directory it creates, and an earlier run
    # (or an earlier release of this code) may have left a wider one behind.
    if stat.S_IMODE(path.stat().st_mode) != 0o700:
        path.chmod(0o700)
    return path


def state_dir() -> Path:
    """The directory holding harness state, created private if it is missing."""
    override = os.environ.get("SREGYM_PROBLEM_STATE_DIR")
    if override:
        return _private(Path(override))
    if HARBOR_ROOT.is_dir():
        return _private(HARBOR_ROOT / "state")
    # Not ``/tmp``: its sticky bit stops deletion, not reading, and a path an
    # unprivileged user can reach is one they can pre-create or watch. The
    # cache directory is the harness user's own and is already where the rest
    # of SREGym keeps its private files.
    return _private(CACHE_DIR)


def state_path(name: str) -> Path:
    """Path for one harness state file. ``name`` keeps its historical spelling."""
    return state_dir() / name


def write_state(path: Path, text: str) -> None:
    """Write harness state so that only the harness user can read it back."""
    _private(path.parent)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    # O_CREAT's mode applies only to a file it creates.
    os.chmod(path, 0o600)
