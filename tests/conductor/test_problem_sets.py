from sregym.conductor.problem_sets import PROBLEM_SETS, SREGYM_1_1_PROBLEMS, SREGYM_2_0_PROBLEMS


def test_every_problem_set_is_registered(monkeypatch):
    import sregym.conductor.problems.registry as registry_module

    monkeypatch.setattr(registry_module, "KubeCtl", lambda: None)
    registered = set(registry_module.ProblemRegistry().PROBLEM_REGISTRY)
    for name, problem_ids in PROBLEM_SETS.items():
        assert set(problem_ids) <= registered, name


def test_sregym_2_0_is_reserved_and_disjoint_from_lite():
    assert PROBLEM_SETS["2.0"] == SREGYM_2_0_PROBLEMS
    assert len(set(SREGYM_2_0_PROBLEMS)) == 6
    # Shipped in the Harbor 1.1 dataset, so they stay in 1.x despite their postmortem origin.
    assert not {p for p in SREGYM_2_0_PROBLEMS if p.startswith("gitlab_notification_")}
    for lite in ("sregym-lite", "sregym-lite-ported"):
        assert not set(SREGYM_2_0_PROBLEMS) & set(PROBLEM_SETS[lite])


def test_1_1_matches_the_release_and_excludes_2_0():
    assert len(SREGYM_1_1_PROBLEMS) == len(set(SREGYM_1_1_PROBLEMS)) == 101
    assert not set(SREGYM_1_1_PROBLEMS) & set(SREGYM_2_0_PROBLEMS)
