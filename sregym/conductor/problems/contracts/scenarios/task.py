"""Read the scenario task contracts under ``tasks/``.

Each directory holds one scenario's contract files: the incident ticket
(``instruction.md``), task metadata (``task.toml``), the reference repair
(``solve.sh``), the fault/workload overlay (``task.values.yaml``) and the
grading contract (``ground-truth.yaml``). They are never rendered into the
cluster; problems read thresholds, load profiles and root-cause text from them.
"""

from __future__ import annotations

import copy
import functools
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

TASKS_DIR = Path(__file__).resolve().parent / "tasks"

# The Harbor episode-control paragraph that closes every ticket. SREGym agents
# report and hand back through the conductor's submission API instead.
_HARBOR_PARAGRAPH = re.compile(r"\n\s*When you trust the (?:fix|repair).*\Z", re.DOTALL)


@dataclass(frozen=True)
class ScenarioTask:
    slug: str
    directory: Path

    @classmethod
    @functools.cache
    def load(cls, slug: str) -> ScenarioTask:
        directory = TASKS_DIR / slug
        if not (directory / "ground-truth.yaml").is_file():
            raise FileNotFoundError(f"Scenario task contract not found: {directory}")
        return cls(slug=slug, directory=directory)

    # ------------------------------------------------------------------ raw files
    @functools.cached_property
    def ground_truth(self) -> dict[str, Any]:
        return yaml.safe_load((self.directory / "ground-truth.yaml").read_text())

    @functools.cached_property
    def task_values(self) -> dict[str, Any]:
        return yaml.safe_load((self.directory / "task.values.yaml").read_text()) or {}

    @functools.cached_property
    def metadata(self) -> dict[str, Any]:
        with (self.directory / "task.toml").open("rb") as handle:
            return tomllib.load(handle)["metadata"]

    @functools.cached_property
    def instruction(self) -> str:
        return (self.directory / "instruction.md").read_text()

    # ------------------------------------------------------------------ derived views
    @property
    def ticket(self) -> str:
        """The incident report as a user filed it, without Harbor's hand-back paragraph."""
        text = _HARBOR_PARAGRAPH.sub("", self.instruction).strip()
        # Hard-wrapped tickets read better as paragraphs inside a prompt.
        paragraphs = [" ".join(p.split()) for p in re.split(r"\n\s*\n", text) if p.strip()]
        return "\n\n".join(paragraphs)

    @property
    def soak_s(self) -> float:
        return float(self.metadata.get("soak_s", 180.0))

    @property
    def thresholds(self) -> dict[str, Any]:
        return copy.deepcopy(self.ground_truth.get("thresholds") or {})

    @property
    def outcome_check_ids(self) -> list[str]:
        verification = self.ground_truth.get("verification") or {}
        return [c.get("id") for c in (verification.get("outcome") or {}).get("checks", [])]

    @property
    def gates_latency(self) -> bool:
        """A scenario grades latency only where an outcome check references it."""
        return any("latency" in (check_id or "") for check_id in self.outcome_check_ids)

    @property
    def public_requirements(self) -> list[dict[str, str]]:
        """The obligations the contract marks public, as ``{id, text}`` pairs.

        Every graded check names the requirement ids it enforces, and each
        requirement's text refers to the bands as "the disclosed limit", "the
        disclosed floor" and "the disclosed thresholds". The texts themselves are
        written at different depths per task: 019's are fragments quoted straight
        out of its own ticket, while 002's and 005's spell the obligation out in
        verifier detail and name the injected faults while doing so. They are the
        traceability map from a graded check back to a public obligation, not a
        section to paste into a prompt -- which is why
        :meth:`ScenarioProblem.compose_acceptance_criteria` publishes the bands
        these texts call disclosed rather than the texts.
        """
        verification = self.ground_truth.get("verification") or {}
        return [dict(requirement) for requirement in (verification.get("public_requirements") or [])]

    @property
    def restart_identity(self) -> dict[str, Any]:
        """Services whose running instance the repair must preserve, and the verifier's exemption."""
        return copy.deepcopy((self.ground_truth.get("docker_state") or {}).get("restart_identity") or {})

    @property
    def answer_key(self) -> list[dict[str, str]]:
        """The (service, component, mechanism) findings the incident is graded on."""
        findings = self.ground_truth.get("ground_truth_set") or [self.ground_truth.get("ground_truth")]
        return [f for f in findings if f]

    def load_profile(self) -> tuple[str, dict[str, Any]]:
        """The load generator profile the task ran: (name, profile body)."""
        loadgen = self.task_values.get("loadgen") or {}
        name = loadgen.get("profile") or self.metadata.get("profile")
        document = yaml.safe_load(loadgen.get("profilesYaml") or "") or {}
        profiles = document.get("profiles") or {}
        if not isinstance(name, str) or name not in profiles:
            raise ValueError(f"{self.slug}: load profile {name!r} has no inline definition")
        return name, copy.deepcopy(profiles[name])
