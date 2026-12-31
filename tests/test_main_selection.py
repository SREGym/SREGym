"""Benchmark CLI problem selection without launching a cluster or agent."""

import pytest

from main import parse_args
from sregym.conductor.problem_sets import PROBLEM_SETS, SREGYM_2_0_PROBLEMS


@pytest.mark.parametrize("argv", [[], ["--agent", "codex", "--stages", "mitigation"]])
def test_default_is_the_full_2_0_suite(argv):
    args = parse_args(argv)
    assert args.problem is None
    assert args.suite == "2.0"
    assert PROBLEM_SETS[args.suite] == SREGYM_2_0_PROBLEMS


@pytest.mark.parametrize("suite", PROBLEM_SETS)
def test_explicit_suite_is_preserved(suite):
    args = parse_args(["--suite", suite])
    assert args.suite == suite
    assert args.problem is None


@pytest.mark.parametrize("extra", [[], ["--use-external-harness"]])
def test_single_problem_does_not_inherit_the_default_suite(extra):
    args = parse_args(["--problem", "network_policy_block", *extra])
    assert args.problem == "network_policy_block"
    assert args.suite is None


def test_external_harness_does_not_inherit_a_suite():
    assert parse_args(["--use-external-harness"]).suite is None


@pytest.mark.parametrize("extra", [["--problem", "network_policy_block"], ["--use-external-harness"]])
def test_explicit_suite_is_still_exclusive(extra):
    with pytest.raises(SystemExit) as exc:
        parse_args(["--suite", "2.0", *extra])
    assert exc.value.code == 2
