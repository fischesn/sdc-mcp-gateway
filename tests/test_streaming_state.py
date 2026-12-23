from __future__ import annotations

from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

import pytest

from sdc_mcp_gateway.config import GatewayConfig
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.streaming_resources import StreamingResourceRegistry
from sdc_mcp_gateway.sdc.state_store import (
    EntityUpdate, ReportFrame, VersionedStateStore, source_epoch,
)
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer

P = "urn:uuid:ir3-test"


class Clock:
    wall = 1000.0
    mono = 10.0

    def tick(self, seconds=1):
        self.wall += seconds
        self.mono += seconds


def metric(version=0, value=72, handle="m0", source=1000.0):
    return EntityUpdate("metric", handle, 0, version, {
        "handle": handle, "code": "147842",
        "coding_system": "urn:oid:1.2.840.10004.1.1.1.0.0.1",
        "value": value, "unit": "/min", "unit_coding_system": "http://unitsofmeasure.org",
        "timestamp": "1970-01-01T00:16:40Z", "validity": "Vld",
    }, source)


def context(handle, version=0, association="Assoc"):
    return EntityUpdate("context", handle, 0, version, {
        "handle": handle, "descriptor_handle": "patient", "type": "PatientContextState",
        "association": association,
    })


def frame(c, version=0, entities=None, generation=1, sequence="epoch1", kind="metric"):
    return ReportFrame(P, generation, sequence, None, version, kind,
                       tuple(entities or [metric()]), c.wall, c.mono)


def setup_store(**kwargs):
    c = Clock()
    s = VersionedStateStore({P: "monitor"}, wall_clock=lambda: c.wall,
                            monotonic_clock=lambda: c.mono, **kwargs)
    s.begin_session(P)
    assert s.install(frame(c), {"m0": 0, "m1": 0, "patient": 0, "alarm": 0})
    return c, s


def test_live_resource_read_never_invokes_network_and_preserves_scope():
    c, s = setup_store()
    consumer = StreamingSdcConsumer({P: "monitor"}, ssl_context_container=object())
    consumer.store = s
    registry = StreamingResourceRegistry(consumer, load_mapping("config/informatics-ir2/mapping.json"))
    before = registry.read("sdc://devices/ir3-test/metrics").data[0]
    c.tick()
    s.apply(frame(c, 1, [metric(1, 80, source=c.wall)]))
    after = registry.read("sdc://devices/ir3-test/metrics").data[0]
    assert before["value"] == 72 and after["value"] == 80
    assert after["provider_id"] == P
    assert after["state_metadata"]["state_version"] == 1
    assert registry.read("sdc://devices/ir3-test/state").data["update_sequence"] == 2
    assert len(registry.read("sdc://devices/ir3-test/history").data) == 2
    assert registry.read("sdc://health").data["streaming"]
    assert len(registry.read("sdc://resources").data) == 10


def test_duplicates_old_reports_and_same_version_conflicts():
    c, s = setup_store()
    current = frame(c, 1, [metric(1, 80)])
    assert s.apply(current)["accepted"] == 1
    assert s.apply(current)["accepted"] == 0
    assert s.statistics(P)["duplicate"] == 1
    assert s.apply(frame(c, 1, [metric(0, 99)]))["accepted"] == 0
    assert s.snapshots()[0].metrics[0].value == 80
    outcome = s.apply(frame(c, 1, [metric(1, 99)]))
    assert outcome["requires_snapshot"]
    assert not s.statistics(P)["complete"]


def test_later_global_version_does_not_hide_an_unrelated_state():
    c, s = setup_store()
    assert s.apply(frame(c, 2, [metric(2, 90)]))["requires_snapshot"]
    # An older global report can still carry a new state for another descriptor.
    assert s.apply(frame(c, 1, [metric(1, 75, "m1")]))["accepted"] == 1
    assert {m.handle: m.value for m in s.snapshots()[0].metrics} == {"m0": 90, "m1": 75}
    assert not s.statistics(P)["complete"]


def test_snapshot_floor_epoch_and_generation_guard():
    c, s = setup_store()
    s.apply(frame(c, 1, [metric(1, 80)]))
    assert s.install(frame(c, 3, [metric(1, 80)]), {"m0": 0})
    assert s.apply(frame(c, 2, [metric(2, 99)]))["accepted"] == 0
    old = frame(c, 4, [metric(2, 99)])
    generation = s.begin_session(P)
    assert s.install(frame(c, 0, [metric(0, 60)], generation, "epoch2"), {"m0": 0})
    assert s.apply(old)["reason"] == "retired_generation"
    assert s.apply(replace(old, generation=generation))["reason"] == "retired_epoch"
    assert s.snapshots()[0].metrics[0].value == 60


def test_unknown_epoch_requires_authoritative_full_read():
    c, s = setup_store()
    assert s.apply(frame(c, 1, [metric(1, 99)], sequence="other"))["requires_snapshot"]
    assert s.snapshots()[0].metrics[0].value == 72
    assert s.snapshots()[0].freshness == "invalid"


def test_snapshot_rollback_and_descriptor_change_are_not_silent():
    c, s = setup_store()
    s.apply(frame(c, 1, [metric(1, 80)]))
    assert not s.install(frame(c), {"m0": 0})
    assert s.snapshots()[0].metrics[0].value == 80
    assert s.apply(frame(c, 2, [replace(metric(2, 90), descriptor_version=1)]))["requires_snapshot"]
    assert s.snapshots()[0].metrics[0].value == 80


def test_resync_does_not_make_unchanged_values_new():
    c, s = setup_store(stale_after_s=2)
    c.tick(4)
    assert s.install(frame(c), {"m0": 0})
    view = s.snapshots()[0]
    metadata = view.metrics[0].raw["stream"]
    assert metadata["receipt_age_ms"] == 4000
    assert metadata["source_age_ms"] == 4000
    assert view.freshness == "stale"
    assert view.raw_mdib["stream"]["last_verified_contact_age_ms"] == 0


@pytest.mark.parametrize("source,expected", [(None, "invalid"), (1010, "invalid"),
                                            (990, "stale"), (1000, "fresh")])
def test_source_time_and_receive_time_are_distinct(source, expected):
    c, s = setup_store(stale_after_s=3)
    s.apply(frame(c, 1, [metric(1, source=source)]))
    assert s.snapshots()[0].metrics[0].freshness == expected


def test_disconnect_keeps_history_but_does_not_serve_fresh_data():
    c, s = setup_store()
    s.invalidate(P, "network_down", disconnected=True)
    view = s.snapshots()[0]
    assert view.provider_status == "disconnected" and view.freshness == "unavailable"
    assert view.metrics[0].value == 72
    assert view.metrics[0].freshness == "unavailable"
    assert s.history(P)


def test_patient_association_is_not_last_descriptor_seen():
    c, s = setup_store()
    s.apply(frame(c, 1, [context("p1")], kind="context"))
    assert s.snapshots()[0].context.patient_ref == "p1"
    s.apply(frame(c, 2, [context("p1", 1, "Dis"), context("p2")], kind="context"))
    assert s.snapshots()[0].context.patient_ref == "p2"
    s.apply(frame(c, 3, [context("p3")], kind="context"))
    assert s.snapshots()[0].context.patient_ref is None  # multiple associations are ambiguous


def test_bounded_history_and_defensive_copies():
    c, s = setup_store(history_limit=2, history_window_s=3)
    for v in range(1, 5):
        s.apply(frame(c, v, [metric(v, 72 + v)]))
    assert len(s.history(P)) == 2
    s.snapshots()[0].metrics[0].value = 999
    s.history(P)[0]["entities"][0]["value"] = 999
    assert s.snapshots()[0].metrics[0].value == 76
    c.tick(4)
    assert not s.history(P)


def test_atomic_single_report_with_concurrent_readers():
    c, s = setup_store()
    s.install(frame(c, entities=[metric(handle="m0"), metric(handle="m1")]), {"m0": 0, "m1": 0})

    def writer():
        for v in range(1, 100):
            s.apply(frame(c, v, [metric(v, v, "m0"), metric(v, v, "m1")]))

    def reader():
        for _ in range(200):
            values = [m.value for m in s.snapshots()[0].metrics]
            assert values[0] == values[1]

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(writer)] + [pool.submit(reader) for _ in range(3)]
        for job in jobs:
            job.result()


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), 1e30, "bad", "2026-01-01"])
def test_invalid_timestamps_are_not_fresh(value):
    assert source_epoch(value) is None


@pytest.mark.parametrize("kwargs", [
    {"stale_after_s": 0}, {"history_limit": 0}, {"history_window_s": 0},
    {"future_tolerance_s": -1},
])
def test_invalid_limits_rejected(kwargs):
    with pytest.raises(ValueError):
        VersionedStateStore({P: None}, **kwargs)


def test_streaming_configuration_fails_closed():
    for payload in [
        {"sdc": {"adapter": "sdc11073-stream"}},
        {"sdc": {"adapter": "sdc11073-stream", "provider_whitelist": [P], "tls_dir": "lab"},
         "gateway": {"mode": "dry-run-tools", "allow_tools": True}},
    ]:
        with pytest.raises(ValueError):
            GatewayConfig.model_validate(payload)
    with pytest.raises(ValueError):
        StreamingSdcConsumer({P: None}, ssl_context_container=object(),
                            endpoints={P: ["http://127.0.0.1"]})


def test_real_mdib_normalization_skips_system_context_component():
    from pathlib import Path
    from sdc_mcp_gateway.sdc.semantic_profiles import load_profile_mdib
    from sdc_mcp_gateway.sdc.stream_normalizer import normalize_states
    mdib = load_profile_mdib(Path("config/informatics-ir3/stream-monitor.xml"))
    descriptors = {d.Handle: d for d in mdib.descriptions.objects}
    rows = normalize_states(list(mdib.states.objects) + list(mdib.context_states.objects), descriptors)
    assert sum(r.kind == "metric" for r in rows) == 6
    assert all(r.content["descriptor_handle"] != "SC.mds0" for r in rows if r.kind == "context")


def test_invalidity_and_provider_identity_collision():
    c, s = setup_store()
    bad = metric(1)
    bad.content["validity"] = "Inv"
    s.apply(frame(c, 1, [bad]))
    assert s.snapshots()[0].metrics[0].freshness == "invalid"
    with pytest.raises(ValueError, match="collide"):
        VersionedStateStore({"urn:uuid:a": None, "a": None})


def test_readers_do_not_reset_age_and_history_crosses_epochs():
    c, s = setup_store(stale_after_s=1)
    c.tick(2)
    for _ in range(10):
        assert s.snapshots()[0].metrics[0].freshness == "stale"
    generation = s.begin_session(P)
    s.install(frame(c, entities=[metric(source=c.wall)], generation=generation,
                    sequence="epoch2"), {"m0": 0})
    assert {row["sequence_id"] for row in s.history(P)} == {"epoch1", "epoch2"}


def test_full_snapshot_cannot_roll_back_or_rewrite_an_element():
    c, s = setup_store()
    s.apply(frame(c, 1, [metric(1, 80)]))
    assert not s.install(frame(c, 2, [metric(0, 99)]), {"m0": 0})
    assert not s.install(frame(c, 2, [metric(1, 99)]), {"m0": 0})
    assert s.snapshots()[0].metrics[0].value == 80
    assert s.snapshots()[0].context.raw["stream"]["snapshot_complete"] is False

