from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from sdc_mcp_gateway.revision.review_fixture import PROVIDER, ReviewFixture
from sdc_mcp_gateway.revision.streaming_review_evidence import AUTH, mutate
from sdc_mcp_gateway.safety.streaming_review import ReviewRequest, StreamingReviewWorkflow


@pytest.mark.parametrize("scope", ["full", "dependencies"])
@pytest.mark.parametrize("threshold", [1, 2, 5, 10, 30])
@pytest.mark.parametrize("offset", [-.001, 0, .001])
def test_freshness_boundary_recomputed_without_refreshing_old_arrivals(scope, threshold, offset):
    f = ReviewFixture(threshold, scope)
    f.workflow.propose("p", f.request, proposer="tester", ttl_s=120)
    f.clock.tick(threshold + offset)
    f.sync()
    result = f.workflow.decide("p", action="approve", authorization=AUTH)
    assert result["proposal"]["state"] == ("approved" if offset <= 0 else "expired")


@pytest.mark.parametrize("scope", ["full", "dependencies"])
@pytest.mark.parametrize("change", ["unrelated_metric", "unrelated_quality", "unrelated_old_source"])
def test_dependency_closure_is_explicit_not_whole_provider(scope, change):
    f = ReviewFixture(5, scope)
    proposal = f.workflow.propose("p", f.request, proposer="tester")
    assert proposal["binding"]["required_metric_handles"] == ["m0"]
    mutate(f, change, 5)
    result = f.workflow.decide("p", action="approve", authorization=AUTH)
    assert result["proposal"]["state"] == ("approved" if scope == "dependencies" else "expired")


@pytest.mark.parametrize("scenario", ["context", "alarm_source", "mapping_same_version",
                                      "policy_same_version", "provider_epoch", "profile"])
def test_mandatory_nonmetric_dependencies_cannot_be_omitted(scenario):
    f = ReviewFixture(scope="dependencies")
    f.workflow.propose("p", f.request, proposer="tester")
    mutate(f, scenario, 5)
    assert f.workflow.decide("p", action="approve", authorization=AUTH)["proposal"]["state"] == "expired"


def test_get_and_export_are_copies_and_never_execution_capabilities():
    f = ReviewFixture()
    f.workflow.propose("p", f.request, proposer="tester")
    copy = f.workflow.get("p")
    copy["request"]["note"] = "modified"
    copy["executed"] = True
    assert f.workflow.get("p")["request"]["note"] == f.request.note
    assert f.workflow.get("p")["executed"] is False
    f.workflow.decide("p", action="approve", authorization=AUTH)
    exported = f.workflow.export("p")
    assert exported["dry_run"] and not exported["executed"] and not exported["write_operations_allowed"]
    # Later source changes cannot turn a historical record into a current-state lease.
    f.update("m0", value=90)
    assert "historical" in f.workflow.export("p")["scope"]


def test_concurrent_decisions_only_record_once():
    f = ReviewFixture()
    f.workflow.propose("p", f.request, proposer="tester")
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(f.workflow.decide, "p", action="approve", authorization=AUTH)
                for _ in range(2)]
        results = [job.result() for job in jobs]
    assert sum(r["decision_recorded"] for r in results) == 1
    assert len(f.workflow.get("p")["transitions"]) == 2


def test_monotonic_ttl_survives_wall_clock_rollback():
    f = ReviewFixture()
    f.workflow.propose("p", f.request, proposer="tester", ttl_s=1)
    f.clock.tick(2)
    f.clock.wall -= 100
    assert f.workflow.decide("p", action="approve", authorization=AUTH)["reason"] == "authorization_window_expired"


def test_ttl_is_rechecked_after_slow_revalidation():
    f = ReviewFixture()
    f.workflow.propose("p", f.request, proposer="tester", ttl_s=1)
    def delayed():
        f.clock.tick(2)
        return f.store.snapshots()
    f.workflow._snapshots = delayed
    assert f.workflow.decide("p", action="approve", authorization=AUTH)["reason"] == "authorization_window_expired"


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_invalid_threshold_is_rejected(value):
    f = ReviewFixture()
    with pytest.raises(ValueError):
        StreamingReviewWorkflow(f.store.snapshots, f.mapping, f.policy, freshness_s=value)


def test_receipt_age_and_source_age_are_checked_independently():
    f = ReviewFixture()
    f.workflow.propose("p", f.request, proposer="tester")
    # Isolate monotonic ageing; UTC clock correction masks the source age.
    f.clock.mono += 6
    f.sync()
    assert f.workflow.decide("p", action="approve", authorization=AUTH)["reason"] == "stale_dependency"


def test_invalid_open_is_recorded_as_denied_and_duplicate_ids_rejected():
    f = ReviewFixture()
    f.store.invalidate(PROVIDER, "test", disconnected=True)
    assert f.workflow.propose("p", f.request, proposer="tester")["state"] == "denied"
    with pytest.raises(ValueError):
        f.workflow.propose("p", f.request, proposer="tester")
    with pytest.raises(ValueError):
        ReviewRequest(device_id="a", alarm_handle="b", note=" ", input_reference="test")


def test_arbitrary_or_missing_dependency_cannot_be_treated_as_empty_set():
    f = ReviewFixture(scope="dependencies")
    old = f.entities["a0"]
    f.entities["a0"] = replace(old, content=old.content | {"source_metric_handles": []},
                               state_version=1)
    f.mdib_version += 1
    f.sync()
    assert f.workflow.propose("p", f.request, proposer="tester")["reason"] == "missing_alarm_sources"

