from sregym.conductor.problem_sets import PROBLEM_SETS, SREGYM_1_1_PROBLEMS, SREGYM_3_0_PROBLEMS


def test_every_problem_set_is_registered(monkeypatch):
    import sregym.conductor.problems.registry as registry_module

    monkeypatch.setattr(registry_module, "KubeCtl", lambda: None)
    registered = set(registry_module.ProblemRegistry().PROBLEM_REGISTRY)
    for name, problem_ids in PROBLEM_SETS.items():
        assert set(problem_ids) <= registered, name


def test_sregym_3_0_is_reserved_and_disjoint_from_lite():
    assert PROBLEM_SETS["3.0"] == SREGYM_3_0_PROBLEMS
    assert set(SREGYM_3_0_PROBLEMS) == {
        "gitea_mysql_regional_failover_small",
        "gitea_mysql_regional_failover_large",
        "workspace_gateway_cascade_single",
        "workspace_gateway_cascade_replicated",
        "capacity_grace_expiry_hotel_reservation",
        "stripe_feature_config_single",
    }
    # Shipped in the Harbor 1.1 dataset, so they remain eligible for 2.0.
    assert not {p for p in SREGYM_3_0_PROBLEMS if p.startswith("gitlab_notification_")}
    for lite in ("sregym-lite", "sregym-lite-ported"):
        assert not set(SREGYM_3_0_PROBLEMS) & set(PROBLEM_SETS[lite])


def test_1_1_matches_the_release_and_excludes_3_0():
    assert len(SREGYM_1_1_PROBLEMS) == len(set(SREGYM_1_1_PROBLEMS)) == 101
    assert not set(SREGYM_1_1_PROBLEMS) & set(SREGYM_3_0_PROBLEMS)


def test_2_0_is_the_calibrated_harbor_set_plus_native_only_problems():
    from sregym.conductor.problem_sets import (
        SREGYM_2_0_HARBOR_PROBLEMS,
        SREGYM_2_0_NATIVE_ONLY_PROBLEMS,
        SREGYM_2_0_PROBLEMS,
    )

    assert "1.2" not in PROBLEM_SETS and "1.2-harbor" not in PROBLEM_SETS
    assert PROBLEM_SETS["2.0"] == SREGYM_2_0_PROBLEMS
    assert PROBLEM_SETS["2.0-harbor"] == SREGYM_2_0_HARBOR_PROBLEMS
    assert len(set(SREGYM_2_0_PROBLEMS)) == len(SREGYM_2_0_PROBLEMS) == 21
    assert len(set(SREGYM_2_0_HARBOR_PROBLEMS)) == len(SREGYM_2_0_HARBOR_PROBLEMS) == 17
    assert len(set(SREGYM_2_0_NATIVE_ONLY_PROBLEMS)) == len(SREGYM_2_0_NATIVE_ONLY_PROBLEMS) == 4
    assert set(SREGYM_2_0_HARBOR_PROBLEMS) == {
        "gitea_clinic_records_exposed",
        "gitea_savanna_plans_searchable",
        "gitea_ticket_shop_orders_rejected",
        "gitlab_notification_delayed_audit_replicated",
        "gitlab_notification_intermittent_replicated",
        "gitlab_team_notifications_missing",
        "larder_partner_outages_unpaged",
        "mapwell_customer_keys_suspended",
        "mattermost_debrief_scorecards_missing",
        "mattermost_incident_posts_not_unread",
        "n8n_invoice_payment_incident",
        "priority_preemption_cascade_hotel_reservation",
        "priority_preemption_cascade_saleor",
        "saleor_card_orders_held",
        "saleor_return_refunds_late",
        "slack_distractor_volume_seq_lock",
        "timeline_redis_acl_key_restriction_social_network",
    }
    assert not set(SREGYM_2_0_HARBOR_PROBLEMS) & set(SREGYM_2_0_NATIVE_ONLY_PROBLEMS)
    assert not set(SREGYM_2_0_PROBLEMS) & set(SREGYM_3_0_PROBLEMS)


def test_2_0_native_only_problems_are_the_ones_harbor_cannot_run(monkeypatch):
    from sregym.conductor.problem_sets import SREGYM_2_0_HARBOR_PROBLEMS, SREGYM_2_0_NATIVE_ONLY_PROBLEMS
    from sregym.conductor.problems import registry as registry_module
    from sregym.harbor import adapter

    monkeypatch.setattr(registry_module, "KubeCtl", lambda: None)
    registry = registry_module.ProblemRegistry()
    assert "missing_stale_cache_fallback_astronomy_shop" in SREGYM_2_0_NATIVE_ONLY_PROBLEMS
    long_delay = "missing_stale_cache_fallback_long_delay_astronomy_shop"
    assert long_delay not in PROBLEM_SETS["2.0"]
    assert long_delay in registry.PROBLEM_REGISTRY
    assert adapter.harbor_skip_reason(long_delay, registry)
    for problem_id in SREGYM_2_0_NATIVE_ONLY_PROBLEMS:
        assert adapter.harbor_skip_reason(problem_id, registry), problem_id
    for problem_id in SREGYM_2_0_HARBOR_PROBLEMS:
        assert adapter.harbor_skip_reason(problem_id, registry) is None, problem_id
