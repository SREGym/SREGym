"""Named sets of registered SREGym problems."""

SREGYM_LITE_PROBLEMS = (
    "cronjob_sidecar_blocks_completion_hotel_reservation",
    "edge_request_filter_cpu_saturation",
    "network_policy_block",
    "env_variable_shadowing_astronomy_shop",
    "mutating_webhook_resource_limits_social_network",
    "finalizer_deadlock_controller_hotel_reservation",
    "kafka_poison_pill_hol_block",
    "internal_traffic_policy_local_astronomy_shop",
    "service_dns_resolution_failure_social_network",
    "service_wrong_pod_selection_hotel_reservation",
    "namespace_memory_limit",
    "valkey_auth_disruption",
    "secret_rotation_stale_env_credentials_astronomy_shop",
    "unschedulable_incorrect_port_assignment",
    "duplicate_pvc_mounts_social_network",
    "rolling_update_misconfigured_social_network",
    "search_rate_retry_collapse_hotel_reservation",
)

# SREGym-Lite's faults re-targeted at the larger apps (Frappe,
# Saleor, Slack Spine), in Lite order; see problems/environment_ports.py.
SREGYM_LITE_PORTED_PROBLEMS = (
    "cronjob_sidecar_blocks_completion_frappe",
    "edge_request_filter_cpu_saturation_frappe",
    "network_policy_block_slack_spine",
    "env_variable_shadowing_saleor",
    "mutating_webhook_resource_limits_slack_spine",
    "finalizer_deadlock_controller_frappe",
    "kafka_poison_pill_hol_block_slack_spine",
    "internal_traffic_policy_local_slack_spine",
    "service_dns_resolution_failure_slack_spine",
    "service_wrong_pod_selection_frappe",
    "namespace_memory_limit_saleor",
    "redis_auth_disruption_slack_spine",
    "secret_rotation_stale_env_credentials_saleor",
    "unschedulable_incorrect_port_assignment_frappe",
    "duplicate_pvc_mounts_slack_spine",
    "rolling_update_misconfigured_frappe",
    "search_rate_retry_collapse_slack_spine",
)

# Every problem registered at the 1.1 tag (a90b43cc), in sorted order.
SREGYM_1_1_PROBLEMS = (
    "admission_webhook_tls_mismatch_hotel_reservation",
    "astronomy_shop_ad_service_failure",
    "astronomy_shop_ad_service_high_cpu",
    "astronomy_shop_ad_service_image_slow_load",
    "astronomy_shop_ad_service_manual_gc",
    "astronomy_shop_cart_service_failure",
    "astronomy_shop_failed_readiness_probe",
    "astronomy_shop_payment_service_failure",
    "astronomy_shop_product_catalog_service_failure",
    "auth_miss_mongodb",
    "calico_route_reflector_label_drift_hotel_reservation",
    "capacity_decrease_rpc_retry_storm",
    "cfs_cpu_throttling_hotel_reservation",
    "configmap_drift_hotel_reservation",
    "cronjob_sidecar_blocks_completion_hotel_reservation",
    "cumulative_admission_webhook_timeout_hotel_reservation",
    "duplicate_pvc_mounts_hotel_reservation",
    "duplicate_pvc_mounts_social_network",
    "edge_request_filter_cpu_saturation",
    "env_variable_shadowing_astronomy_shop",
    "ephemeral_port_range_hotel_reservation",
    "expired_tls_hotel_reservation",
    "feature_flag_latent_bug_hotel_reservation",
    "file_descriptor_exhaustion",
    "finalizer_deadlock_controller_hotel_reservation",
    "gc_capacity_degradation",
    "incorrect_image",
    "ingress_misroute",
    "init_container_dependency_hang_hotel_reservation",
    "init_container_dependency_hang_social_network",
    "integer_overflow_primary_key_astronomy_shop",
    "internal_traffic_policy_local_astronomy_shop",
    "kafka_poison_pill_hol_block",
    "kafka_producer_leak",
    "kafka_queue_problems",
    "kubelet_crash",
    "kubelet_eviction_threshold_misconfig",
    "latent_sector_error",
    "liveness_probe_too_aggressive_astronomy_shop",
    "liveness_probe_too_aggressive_hotel_reservation",
    "liveness_probe_too_aggressive_social_network",
    "load_spike_rpc_retry_storm",
    "loadgenerator_flood_homepage",
    "misconfig_app_hotel_res",
    "missing_configmap_hotel_reservation",
    "missing_env_variable_astronomy_shop",
    "missing_service_hotel_reservation",
    "mutating_webhook_resource_limits_social_network",
    "namespace_memory_limit",
    "network_policy_block",
    "nightly_rebalance_oom_hotel_reservation",
    "node_clock_drift_hotel_reservation",
    "node_conntrack_exhaustion_hotel_reservation",
    "operator_invalid_affinity_toleration",
    "operator_non_existent_storage",
    "operator_overload_replicas",
    "operator_security_context_fault",
    "operator_wrong_operator_image",
    "operator_wrong_update_strategy_fault",
    "persistent_volume_affinity_violation",
    "pod_cidr_exhaustion_hotel_reservation",
    "postgres_lock_contention_product_catalog",
    "priority_preemption_cascade_hotel_reservation",
    "psa_restricted_blocks_recreation_hotel_reservation",
    "readiness_probe_misconfiguration_hotel_reservation",
    "resource_request_too_small",
    "revoke_auth_mongodb-1",
    "revoke_auth_mongodb-2",
    "rolling_update_misconfigured_hotel_reservation",
    "rolling_update_misconfigured_social_network",
    "scale_pod_zero_social_net",
    "search_rate_retry_collapse_hotel_reservation",
    "secret_rotation_stale_env_credentials_astronomy_shop",
    "service_dns_resolution_failure_astronomy_shop",
    "service_dns_resolution_failure_social_network",
    "service_port_conflict_astronomy_shop",
    "service_port_conflict_hotel_reservation",
    "service_port_conflict_social_network",
    "service_wrong_pod_selection_hotel_reservation",
    "sidecar_port_conflict_astronomy_shop",
    "sidecar_port_conflict_hotel_reservation",
    "sidecar_port_conflict_social_network",
    "silent_data_corruption",
    "stale_coredns_config_astronomy_shop",
    "stale_coredns_config_social_network",
    "stale_hostaliases_dns_poisoning_astronomy_shop",
    "storage_user_unregistered-1",
    "storage_user_unregistered-2",
    "taint_no_toleration_social_network",
    "trainticket_f17_nested_sql_select_clause_error",
    "trainticket_f22_sql_column_name_mismatch_error",
    "unschedulable_incorrect_port_assignment",
    "update_incompatible_correlated",
    "valkey_auth_disruption",
    "valkey_memory_disruption",
    "workload_imbalance",
    "wrong_bin_usage",
    "wrong_dns_policy_hotel_reservation",
    "wrong_dns_policy_social_network",
    "wrong_service_selector_astronomy_shop",
    "wrong_service_selector_hotel_reservation",
)

# SREGym 1.2: the hard set. Candidates were every registered non-2.0 problem;
# each was calibrated with Claude Code + Opus 5.5 (max effort) and kept only at
# <=1/3 passes, or <=3/5 after two extra attempts.
#
# The 1.2 release is larger than these tuples. SREGym's problem repositories are
# split, and the problems that live outside this one are calibrated and released
# with the rest of 1.2 but cannot be named in a set here: nothing registers them,
# so `--suite 1.2` could not build them. These tuples are 1.2 as this repository
# can run it, not the published count.

# The part calibrated on the Harbor runtime, which is what the Harbor 1.2
# dataset ships.
SREGYM_1_2_HARBOR_PROBLEMS = (
    "frappe_writes_and_queue_oom",
    "frontend_endpointslice_wrong_backend_hotel_reservation",
    "frontend_form_field_limit_social_network",
    "gitlab_notification_delayed_audit_replicated",
    "gitlab_notification_intermittent_replicated",
    "priority_preemption_cascade_hotel_reservation",
    "priority_preemption_cascade_saleor",
    "profile_cache_unresolved_json_references_hotel_reservation",
    "rate_service_wrong_consul_address_hotel_reservation",
    "rolling_update_misconfigured_frappe",
    "slack_distractor_volume_seq_lock",
    "stale_hostaliases_dns_poisoning_astronomy_shop",
    "timeline_redis_acl_key_restriction_social_network",
)

# The part the Harbor runtime (one unprivileged k3s container) cannot run, so
# the adapter skips it with the reason in sregym/harbor/adapter.py. These were
# calibrated natively instead: one privileged DinD KIND/Calico cluster per run,
# on bare metal, under the same rule.
SREGYM_1_2_NATIVE_ONLY_PROBLEMS = (
    "calico_route_reflector_label_drift_hotel_reservation",
    "calico_route_reflector_label_drift_slack_spine",
    "cumulative_admission_webhook_timeout_hotel_reservation",
    "cumulative_admission_webhook_timeout_slack_spine",
    "kubelet_crash",
    "kubelet_eviction_threshold_misconfig_slack_spine",
    "missing_stale_cache_fallback_astronomy_shop",
    "missing_stale_cache_fallback_long_delay_astronomy_shop",
    "workload_imbalance",
    "workload_imbalance_slack_spine",
)

SREGYM_1_2_PROBLEMS = SREGYM_1_2_HARBOR_PROBLEMS + SREGYM_1_2_NATIVE_ONLY_PROBLEMS

# Problems reserved for SREGym 2.0: recreations of published postmortems merged
# after 1.1. They are registered and runnable, but no SREGym 1.x release or
# Harbor 1.x dataset includes them. The postmortem-derived
# gitlab_notification_*_replicated problems are deliberately not here: they
# shipped in the Harbor 1.1 dataset and stay in 1.2.
SREGYM_2_0_PROBLEMS = (
    "gitea_mysql_regional_failover_small",
    "gitea_mysql_regional_failover_large",
    "workspace_gateway_cascade_single",
    "workspace_gateway_cascade_replicated",
    "capacity_grace_expiry_hotel_reservation",
    "stripe_feature_config_single",
)

PROBLEM_SETS = {
    "sregym-lite": SREGYM_LITE_PROBLEMS,
    "sregym-lite-ported": SREGYM_LITE_PORTED_PROBLEMS,
    "1.1": SREGYM_1_1_PROBLEMS,
    "1.2": SREGYM_1_2_PROBLEMS,
    "1.2-harbor": SREGYM_1_2_HARBOR_PROBLEMS,
    "2.0": SREGYM_2_0_PROBLEMS,
}
