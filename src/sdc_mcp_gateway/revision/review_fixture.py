from __future__ import annotations

from dataclasses import replace
from typing import Any, Literal

from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.safety.streaming_review import (
    ReviewPolicy, ReviewRequest, StreamingReviewWorkflow,
)
from sdc_mcp_gateway.sdc.state_store import EntityUpdate, ReportFrame, VersionedStateStore, iso

PROVIDER = "urn:uuid:ir4-synthetic"
DEVICE = "ir4-synthetic"


class ControlledClock:
    def __init__(self) -> None:
        self.wall, self.mono = 1_000_000.0, 1000.0

    def tick(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


class ReviewFixture:
    """Controlled-clock state-store fixture, explicitly not a live protocol test."""
    def __init__(self, threshold: float = 5, scope: Literal["full", "dependencies"] = "full") -> None:
        self.clock = ControlledClock()
        self.store = VersionedStateStore(
            {PROVIDER: "monitor"}, wall_clock=lambda: self.clock.wall,
            monotonic_clock=lambda: self.clock.mono,
        )
        self.generation, self.mdib_version, self.sequence = self.store.begin_session(PROVIDER), 0, "epoch-one"
        self.entities = {
            "m0": self.metric("m0", "147842", "/min", 72),
            "m1": self.metric("m1", "150456", "%", 98),
            "a0": EntityUpdate("alert", "a0", 0, 0, {
                "handle": "a0", "source_metric_handles": ["m0"], "presence": True,
                "code": "synthetic-alarm", "kind": "Phy", "priority": "Me",
                "timestamp": iso(self.clock.wall),
            }, self.clock.wall),
            "p0": EntityUpdate("context", "p0", 0, 0, {
                "handle": "p0", "descriptor_handle": "patient",
                "type": "PatientContextState", "association": "Assoc",
            }),
        }
        self.descriptors = {"m0": 0, "m1": 0, "a0": 0, "patient": 0}
        self.sync()
        self.mapping = load_mapping("config/informatics-ir2/mapping.json")
        self.policy = ReviewPolicy(version="ir4-1", allowed_alarm_handles=["a0"])
        if scope not in {"full", "dependencies"}:
            raise ValueError(scope)
        self.workflow = StreamingReviewWorkflow(
            self.store.snapshots, self.mapping, self.policy, scope=scope,
            freshness_s=threshold, monotonic_clock=lambda: self.clock.mono,
            wall_clock=lambda: self.clock.wall,
        )
        self.request = ReviewRequest(
            device_id=DEVICE, alarm_handle="a0", note="SYNTHETIC TEST: record review of a0 only",
            input_reference="explicit-ir4-tester-fixture",
        )

    def metric(self, handle: str, code: str, unit: str, value: int) -> EntityUpdate:
        return EntityUpdate("metric", handle, 0, 0, {
            "handle": handle, "code": code, "coding_system": "urn:oid:1.2.840.10004.1.1.1.0.0.1",
            "unit": unit, "unit_coding_system": "http://unitsofmeasure.org", "value": value,
            "validity": "Vld", "timestamp": iso(self.clock.wall),
        }, self.clock.wall)

    def frame(self, entities: list[EntityUpdate], kind: str) -> ReportFrame:
        return ReportFrame(PROVIDER, self.generation, self.sequence, None,
                           self.mdib_version, kind, tuple(entities), self.clock.wall, self.clock.mono)

    def sync(self) -> None:
        assert self.store.install(self.frame(list(self.entities.values()), "snapshot"), self.descriptors)

    def update(self, key: str, **changes: Any) -> None:
        old = self.entities[key]
        content = old.content | changes
        updated = replace(old, state_version=old.state_version + 1, content=content)
        self.entities[key] = updated
        self.mdib_version += 1
        assert self.store.apply(self.frame([updated], updated.kind))["accepted"] == 1

