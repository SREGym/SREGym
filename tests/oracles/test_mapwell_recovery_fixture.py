"""A fractional-second repair boundary must not duplicate a customer's batch."""

import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

join = runpy.run_path(str(Path(__file__).parents[1] / "integration/apps/mapwell/qualify_recovery.py"))[
    "recovered_join_value"
]


def test_native_fixture_covers_a_protected_gap_and_preserves_the_replay_prefix(monkeypatch):
    module = runpy.run_path(str(Path(__file__).parents[1] / "integration/apps/mapwell/qualify_recovery.py"))
    native = module["native_counter_block"]
    metric = module["METRIC"]
    old = json.dumps({"__name__": metric, "pod": "retired", "tenant": "customer", "code": "200"})
    live = json.dumps({"__name__": metric, "pod": "live", "tenant": "customer", "code": "200"})
    cpu = json.dumps({"__name__": "process_cpu_seconds_total", "pod": "live"})
    captured = {}

    def install(problem, text, **kwargs):
        captured["text"] = text
        return {"blocks": ["controlled"]}

    monkeypatch.setitem(native.__globals__, "import_counter_block", install)
    problem = SimpleNamespace(
        snapshot={"samples": {old: [(1.1, "0"), (2.1, "0")], live: [(1.2, "0"), (2.2, "0")]}},
        incident={
            "post_loss_window": (10, 100),
            "post_loss_samples": {
                live: {11.2: "0", 12.2: "0", 65.2: "0", 80.2: "0"},
                cpu: {11.2: "0.1", 12.2: "0.2", 65.2: "0.3", 80.2: "0.4"},
            },
        },
        mitigation_oracle=SimpleNamespace(_audit_reference=[]),
    )
    result = native(problem)
    assert result["native_additions"]["live"]["stamp"] == 11.7
    assert result["native_additions"]["retired"]["stamp"] == 1.6
    assert "process_cpu_seconds_total" in captured["text"]
    assert "0.3 65.200" in captured["text"]
    assert "80.200" not in captured["text"]


def test_batch_join_keeps_the_part_measured_by_the_surviving_counter():
    # Audit's whole second contains 13 requests. The surviving samples already
    # account for eight of them; copying all 13 before that scrape is wrong.
    assert join(976, 989, audited_total=1601, surviving_increments=620) == 981


@pytest.mark.parametrize(("total", "increments", "expected"), [(100, 20, 10), (3, 1, 5), (12, 5, 7)])
def test_join_never_invents_counts_outside_the_audited_boundary_bucket(total, increments, expected):
    assert join(5, 10, total, increments) == expected
