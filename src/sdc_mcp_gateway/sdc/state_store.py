from __future__ import annotations

from collections import Counter, deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import math
from threading import RLock
import time
from typing import Any, Callable

from sdc_mcp_gateway.models import (
    AlarmState, ContextState, DeviceSnapshot, FreshnessState, MetricState,
)


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def source_epoch(value: object) -> float | None:
    try:
        if value is None:
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            result = float(value)
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return None
            result = parsed.timestamp()
        if not math.isfinite(result):
            return None
        datetime.fromtimestamp(result, UTC)  # reject timestamps outside representable range
        return result
    except (ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class EntityUpdate:
    kind: str
    handle: str
    descriptor_version: int
    state_version: int
    content: dict[str, Any]
    source_time: float | None = None

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(
            [self.kind, self.handle, self.descriptor_version, self.state_version,
             self.content, self.source_time], sort_keys=True, default=str,
        ).encode()).hexdigest()


@dataclass(frozen=True)
class ReportFrame:
    provider: str
    generation: int
    sequence_id: str
    instance_id: int | None
    mdib_version: int
    kind: str
    entities: tuple[EntityUpdate, ...]
    received_at: float
    received_mono: float
    wire_sha256: str | None = None


@dataclass
class _Element:
    update: EntityUpdate
    received_at: float
    received_mono: float
    report_version: int


@dataclass
class _Provider:
    generation: int = 0
    epoch: tuple[str, int | None] | None = None
    retired_epochs: deque[tuple[str, int | None]] = field(default_factory=lambda: deque(maxlen=8))
    floor: int = -1
    high_water: int = -1
    elements: dict[tuple[str, str], _Element] = field(default_factory=dict)
    descriptors: dict[str, int] = field(default_factory=dict)
    connected: bool = False
    complete: bool = False
    reason: str = "not_connected"
    last_contact: float | None = None
    last_contact_wall: float | None = None
    revision: int = 0
    history: deque[dict[str, Any]] = field(default_factory=deque)
    counters: Counter[str] = field(default_factory=Counter)


class VersionedStateStore:
    """Thread-safe per-provider views; no global or cross-report atomicity claim."""

    def __init__(
        self, providers: dict[str, str | None], *, stale_after_s: float = 5,
        history_limit: int = 128, history_window_s: float = 300,
        future_tolerance_s: float = 1, monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if stale_after_s <= 0 or history_limit < 1 or history_window_s <= 0:
            raise ValueError("Positive age/history bounds required")
        if future_tolerance_s < 0:
            raise ValueError("future_tolerance_s must be nonnegative")
        self.profiles = dict(providers)
        self._providers = {p: _Provider() for p in providers}
        self._ids = {p: p.removeprefix("urn:uuid:").replace(":", "-").replace("/", "-")
                     for p in providers}
        if len(set(self._ids.values())) != len(self._ids):
            raise ValueError("Provider identities collide after resource-ID normalization")
        self.stale_after = stale_after_s
        self.history_limit = history_limit
        self.history_window = history_window_s
        self.future_tolerance = future_tolerance_s
        self._mono, self._wall = monotonic_clock, wall_clock
        self._lock = RLock()

    def begin_session(self, provider: str) -> int:
        with self._lock:
            p = self._providers[provider]
            p.generation += 1
            p.connected = False
            p.complete = False
            p.reason = "connecting"
            return p.generation

    def descriptors(self, provider: str) -> dict[str, int]:
        with self._lock:
            return dict(self._providers[provider].descriptors)

    def invalidate(self, provider: str, reason: str, *, disconnected: bool = False) -> None:
        with self._lock:
            p = self._providers[provider]
            p.complete = False
            p.connected = p.connected and not disconnected
            p.reason = reason
            p.counters[reason] += 1

    def install(self, frame: ReportFrame, descriptors: dict[str, int]) -> bool:
        """A fresh full read is the only authority to establish/re-establish an epoch."""
        with self._lock:
            p = self._providers[frame.provider]
            epoch = (frame.sequence_id, frame.instance_id)
            if frame.generation != p.generation:
                p.counters["retired_generation"] += 1
                return False
            if epoch in p.retired_epochs or (
                p.epoch == epoch and frame.mdib_version < p.high_water
            ):
                p.complete = False
                p.reason = "snapshot_rollback"
                p.counters["snapshot_rollback"] += 1
                return False
            if p.epoch is not None and p.epoch != epoch:
                p.retired_epochs.append(p.epoch)
            same_epoch = p.epoch == epoch
            old = p.elements if same_epoch else {}
            for update in frame.entities:
                descriptor = str(update.content.get("descriptor_handle", update.handle))
                previous = old.get((update.kind, update.handle))
                invalid_descriptor = descriptors.get(descriptor) != update.descriptor_version
                rollback = previous is not None and (
                    update.descriptor_version < previous.update.descriptor_version
                    or update.state_version < previous.update.state_version
                )
                conflict = previous is not None and (
                    update.descriptor_version == previous.update.descriptor_version
                    and update.state_version == previous.update.state_version
                    and update.fingerprint() != previous.update.fingerprint()
                )
                if invalid_descriptor or rollback or conflict:
                    p.complete = False
                    p.reason = "inconsistent_full_snapshot"
                    p.counters[p.reason] += 1
                    return False
            elements: dict[tuple[str, str], _Element] = {}
            for update in frame.entities:
                key = (update.kind, update.handle)
                previous = old.get(key)
                if previous and previous.update.fingerprint() == update.fingerprint():
                    # Successful liveness checks do not refresh old measurement arrivals.
                    elements[key] = previous
                else:
                    elements[key] = _Element(
                        deepcopy(update), frame.received_at, frame.received_mono, frame.mdib_version,
                    )
            p.elements = elements
            p.epoch = epoch
            p.floor = p.high_water = frame.mdib_version
            p.descriptors = dict(descriptors)
            p.connected = p.complete = True
            p.reason = "synchronized"
            p.last_contact, p.last_contact_wall = frame.received_mono, frame.received_at
            p.revision += 1
            p.counters["full_snapshot"] += 1
            self._history(p, frame, list(frame.entities), "full_snapshot")
            return True

    def apply(self, frame: ReportFrame) -> dict[str, Any]:
        with self._lock:
            p = self._providers[frame.provider]
            epoch = (frame.sequence_id, frame.instance_id)
            if frame.generation != p.generation:
                return self._reject(p, "retired_generation")
            if epoch != p.epoch:
                if epoch in p.retired_epochs:
                    return self._reject(p, "retired_epoch")
                p.complete = False
                p.reason = "epoch_change_requires_snapshot"
                return self._reject(p, p.reason)
            if frame.mdib_version <= p.floor:
                return self._reject(p, "at_or_before_snapshot")
            accepted: list[EntityUpdate] = []
            anomalies = False
            for update in frame.entities:
                key = (update.kind, update.handle)
                expected_descriptor = p.descriptors.get(
                    str(update.content.get("descriptor_handle", update.handle))
                )
                if expected_descriptor != update.descriptor_version:
                    p.counters["descriptor_mismatch"] += 1
                    anomalies = True
                    continue
                previous = p.elements.get(key)
                if previous:
                    if update.state_version < previous.update.state_version:
                        p.counters["old_state"] += 1
                        continue
                    if update.state_version == previous.update.state_version:
                        if update.fingerprint() != previous.update.fingerprint():
                            p.counters["same_version_conflict"] += 1
                            anomalies = True
                        else:
                            p.counters["duplicate"] += 1
                        continue
                    if update.state_version > previous.update.state_version + 1:
                        p.counters["state_version_gap"] += 1
                        anomalies = True
                accepted.append(update)
            if frame.mdib_version > p.high_water + 1:
                p.counters["report_version_gap"] += 1
                anomalies = True
            if anomalies:
                p.complete = False
                p.reason = "version_or_descriptor_gap_requires_snapshot"
            for update in accepted:
                p.elements[(update.kind, update.handle)] = _Element(
                    deepcopy(update), frame.received_at, frame.received_mono, frame.mdib_version,
                )
            p.high_water = max(p.high_water, frame.mdib_version)
            if accepted:
                p.last_contact, p.last_contact_wall = frame.received_mono, frame.received_at
                p.revision += 1
                p.counters["accepted_report"] += 1
                p.counters["accepted_" + frame.kind] += 1
                self._history(p, frame, accepted, "report")
            return {"accepted": len(accepted), "complete": p.complete,
                    "accepted_keys": [u.kind + ":" + u.handle for u in accepted],
                    "requires_snapshot": anomalies, "reason": p.reason}

    @staticmethod
    def _reject(p: _Provider, reason: str) -> dict[str, Any]:
        p.counters[reason] += 1
        return {"accepted": 0, "complete": p.complete,
                "accepted_keys": [],
                "requires_snapshot": reason == "epoch_change_requires_snapshot", "reason": reason}

    def _history(
        self, p: _Provider, frame: ReportFrame, entities: list[EntityUpdate], origin: str,
    ) -> None:
        p.history.append({
            "origin": origin, "kind": frame.kind, "sequence_id": frame.sequence_id,
            "instance_id": frame.instance_id, "mdib_version": frame.mdib_version,
            "generation": frame.generation, "store_revision": p.revision,
            "received_at": iso(frame.received_at), "received_mono": frame.received_mono,
            "wire_sha256": frame.wire_sha256, "complete": p.complete,
            "entities": [deepcopy(e.content) | {
                "kind": e.kind, "state_version": e.state_version,
                "descriptor_version": e.descriptor_version,
                "source_timestamp": iso(e.source_time) if e.source_time is not None else None,
            } for e in entities],
        })
        self._prune(p)

    def _prune(self, p: _Provider) -> None:
        cutoff = self._mono() - self.history_window
        while p.history and (
            len(p.history) > self.history_limit or p.history[0]["received_mono"] < cutoff
        ):
            p.history.popleft()

    def history(self, provider: str) -> list[dict[str, Any]]:
        with self._lock:
            p = self._providers[provider]
            self._prune(p)
            return deepcopy(list(p.history))

    def statistics(self, provider: str) -> dict[str, Any]:
        with self._lock:
            p = self._providers[provider]
            return dict(p.counters) | {
                "generation": p.generation, "revision": p.revision,
                "complete": p.complete, "reason": p.reason, "connected": p.connected,
            }

    def snapshots(self) -> list[DeviceSnapshot]:
        with self._lock:
            return [self._snapshot(provider, p) for provider, p in self._providers.items()]

    def _snapshot(self, provider: str, p: _Provider) -> DeviceSnapshot:
        mono, wall = self._mono(), self._wall()
        metrics: list[MetricState] = []
        alarms: list[AlarmState] = []
        context_rows: list[dict[str, Any]] = []
        source_metadata: dict[str, Any] = {}
        for (kind, _), element in sorted(p.elements.items()):
            update = element.update
            age = None if update.source_time is None else (wall - update.source_time) * 1000
            receipt_age = max(0, (mono - element.received_mono) * 1000)
            metadata = {
                "source_timestamp": iso(update.source_time) if update.source_time is not None else None,
                "source_age_ms": age, "receipt_age_ms": receipt_age,
                "received_at": iso(element.received_at), "state_version": update.state_version,
                "descriptor_version": update.descriptor_version,
                "report_mdib_version": element.report_version, "instance_id": p.epoch[1] if p.epoch else None,
                "clock_assumption": "provider and gateway UTC clocks within configured tolerance",
                "future_timestamp": age is not None and age < -self.future_tolerance * 1000,
                "sequence_id": p.epoch[0] if p.epoch else "unknown",
                "generation": p.generation, "store_revision": p.revision,
                "provider_status": "connected" if p.connected else "disconnected",
                "snapshot_complete": p.complete,
            }
            if kind == "metric":
                metric = MetricState.model_validate(deepcopy(update.content))
                if not p.connected:
                    metric.freshness = "unavailable"
                elif not p.complete or age is None or metadata["future_timestamp"]:
                    metric.freshness = "invalid"
                elif metric.validity and metric.validity.lower() not in {"vld", "valid"}:
                    metric.freshness = "invalid"
                elif max(age, receipt_age) > self.stale_after * 1000:
                    metric.freshness = "stale"
                else:
                    metric.freshness = "fresh"
                metric.raw["stream"] = metadata
                metrics.append(metric)
            elif kind == "alert":
                alarm = AlarmState.model_validate(deepcopy(update.content))
                alarm.raw["stream"] = metadata
                alarms.append(alarm)
            elif kind == "context":
                context_rows.append(deepcopy(update.content) | metadata)
            elif kind == "metadata":
                source_metadata = deepcopy(update.content)
        refs: dict[str, str | None] = {}
        for name in ("patient", "location", "operator", "workflow"):
            active = [row["handle"] for row in context_rows
                      if name in row["type"].lower() and row["association"] == "Assoc"]
            refs[name + "_ref"] = active[0] if len(active) == 1 else None
        context = ContextState(**refs, raw={
            "context_states": context_rows, "association_selection": "exactly_one_Assoc_per_kind",
            "stream": {
                "provider_status": "connected" if p.connected else "disconnected",
                "snapshot_complete": p.complete,
                "sequence_id": p.epoch[0] if p.epoch else "unknown",
                "generation": p.generation, "store_revision": p.revision,
            },
        })
        contact_age = None if p.last_contact is None else max(0, mono - p.last_contact) * 1000
        nonfresh = {m.freshness for m in metrics if m.freshness != "fresh"}
        freshness: FreshnessState = (
            "unavailable" if not p.connected else "invalid" if not p.complete
            else "stale" if contact_age is not None and contact_age > self.stale_after * 1000
            else "invalid" if "invalid" in nonfresh else "stale" if nonfresh else "fresh"
        )
        known_source = [e.update.source_time for e in p.elements.values()
                        if e.update.kind == "metric" and e.update.source_time is not None]
        return DeviceSnapshot(
            device_id=self._ids[provider], provider_epr=provider, profile_id=self.profiles[provider],
            display_name=str(source_metadata.get("display_name") or provider),
            metrics=metrics, alarms=alarms, context=context,
            sequence_id=p.epoch[0] if p.epoch else "unknown",
            mdib_version=max(0, p.high_water), update_sequence=p.revision,
            source_timestamp=iso(min(known_source)) if known_source else "unknown",
            gateway_received_at=iso(p.last_contact_wall) if p.last_contact_wall is not None else "unknown",
            age_of_information_ms=max(0, (wall - min(known_source)) * 1000) if known_source else 0,
            provider_status="connected" if p.connected else "disconnected",
            freshness=freshness,
            freshness_reason=p.reason if not p.complete else "per_element_source_and_receipt_age",
            raw_mdib={"kind": "subscription_state",
                      **({"source_metadata": source_metadata} if source_metadata else {}),
                      "stream": {
                "generation": p.generation, "instance_id": p.epoch[1] if p.epoch else None,
                "snapshot_floor": p.floor, "report_high_water": p.high_water,
                "store_revision": p.revision, "complete": p.complete,
                "last_verified_contact_age_ms": contact_age,
                "source_time_known": bool(known_source),
                "atomicity": "one_provider_cache_view; separate reports/providers are not atomic",
                "counters": dict(p.counters),
            }},
        )

