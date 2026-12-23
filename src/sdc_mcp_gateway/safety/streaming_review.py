from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import json
import math
from threading import RLock
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sdc_mcp_gateway.mapping.mapper import SdcMieMapper
from sdc_mcp_gateway.models import DeviceSnapshot, MappingDocument
from sdc_mcp_gateway.safety.authorization import AuthorizationContext


class ReviewRequest(BaseModel):
    """Explicit tester input, never an agent-selected treatment or device command."""
    model_config = ConfigDict(extra="forbid")
    device_id: str = Field(min_length=1)
    alarm_handle: str = Field(min_length=1)
    note: str = Field(min_length=1, max_length=1000)
    input_reference: str = Field(min_length=1)
    synthetic: Literal[True] = True

    @field_validator("device_id", "alarm_handle", "note", "input_reference")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Review input must not be blank")
        return value


class ReviewPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1)
    allowed_alarm_handles: list[str] = Field(min_length=1)
    purpose: Literal["document_synthetic_alarm_review"] = "document_synthetic_alarm_review"
    require_active: bool = True


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


VOLATILE = frozenset({
    "observed_at", "age_of_information_ms", "source_age_ms", "receipt_age_ms",
    "last_verified_contact_age_ms", "future_timestamp", "freshness", "freshness_reason",
    "provider_status", "snapshot_complete", "store_revision", "update_sequence",
    "report_high_water", "snapshot_floor", "counters", "complete",
})


def stable(value: Any) -> Any:
    """Remove derived observations, not source values, timestamps or entity versions."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


class StreamingReviewWorkflow:
    """Host-local review receipts over live observations, with no device capability.

    Approval describes the sampled view at decision time, not a lease over future
    device state. Identity is provided by the host; this class does not authenticate
    a person. No approval/identity endpoint is exposed through MCP.
    """
    def __init__(
        self, snapshots: Callable[[], list[DeviceSnapshot]], mapping: MappingDocument,
        policy: ReviewPolicy, *, scope: Literal["full", "dependencies"] = "full",
        freshness_s: float = 5, monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if scope not in {"full", "dependencies"} or not math.isfinite(freshness_s) or freshness_s <= 0:
            raise ValueError("Explicit scope and finite positive freshness required")
        self._snapshots, self.scope, self.freshness_s = snapshots, scope, freshness_s
        self._mono, self._wall = monotonic_clock, wall_clock
        self._lock = RLock()
        self._records: dict[str, dict[str, Any]] = {}
        self._deadlines: dict[str, float] = {}
        self.configure(mapping, policy)

    def configure(self, mapping: MappingDocument, policy: ReviewPolicy) -> None:
        with self._lock:
            if mapping.schema_version != "1.1":
                raise ValueError("Review requires qualified mapping 1.1")
            self._mapping = mapping.model_copy(deep=True)
            self._policy = policy.model_copy(deep=True)
            self._config = {
                "mapping": digest(mapping.model_dump(mode="json")),
                "policy": digest(policy.model_dump(mode="json")),
                "freshness_s": self.freshness_s, "future_tolerance_s": 1,
            }

    def _view(self, request: ReviewRequest) -> tuple[dict[str, Any], str | None]:
        devices = [s for s in self._snapshots() if s.device_id == request.device_id]
        if len(devices) != 1:
            return {}, "target_device_unavailable_or_ambiguous"
        device = devices[0]
        raw = device.model_dump(mode="json")
        stream = device.raw_mdib.get("stream", {})
        identity = {k: raw[k] for k in (
            "device_id", "provider_epr", "profile_id", "sequence_id",
        )}
        identity.update({k: stream.get(k) for k in ("generation", "instance_id")})
        view: dict[str, Any] = {"identity": identity, "configuration": dict(self._config)}
        if device.provider_status != "connected":
            return view, "provider_unavailable"
        if stream.get("complete") is not True:
            return view, "incomplete_snapshot"
        contact = stream.get("last_verified_contact_age_ms")
        if not self._finite(contact) or contact < 0 or contact > self.freshness_s * 1000:
            return view, "connection_health_expired"
        if request.alarm_handle not in self._policy.allowed_alarm_handles:
            return view, "alarm_not_allowed"
        alarms = [a for a in device.alarms if a.handle == request.alarm_handle]
        if len(alarms) != 1:
            return view, "target_alarm_unavailable_or_ambiguous"
        alarm = alarms[0]
        if self._policy.require_active and alarm.presence is not True:
            return view, "alarm_not_active"
        required = sorted(set(alarm.source_metric_handles))
        if not required:
            return view, "missing_alarm_sources"
        metrics = {m.handle: m for m in device.metrics}
        if len(metrics) != len(device.metrics) or not set(required) <= set(metrics):
            return view, "missing_or_ambiguous_source_metric"
        selected = sorted(metrics) if self.scope == "full" else required
        mapped = {m.handle: m for m in SdcMieMapper(self._mapping).map_device_metrics(device)}
        for handle in selected:
            metric = metrics[handle]
            metadata = metric.raw.get("stream", {})
            if metric.validity is None or metric.validity.lower() not in {"vld", "valid"}:
                return view, "invalid_metric_quality"
            source, receipt = metadata.get("source_age_ms"), metadata.get("receipt_age_ms")
            if not self._finite(source) or not self._finite(receipt) or receipt < 0:
                return view, "unknown_source_or_receipt_time"
            if source < -1000:
                return view, "future_source_time"
            if max(source, receipt) > self.freshness_s * 1000:
                return view, "stale_dependency"
            if mapped[handle].mapping_state != "mapped":
                return view, "unresolved_metric_semantics"
        # Context association is not aged as a measurement; preserve every state
        # and its versions so patient/reference changes and ambiguity invalidate.
        context = stable(raw["context"])
        view.update({
            "required_metric_handles": required, "selected_metric_handles": selected,
            "context": context, "alarm": stable(alarm.model_dump(mode="json")),
            "metrics": [stable(metrics[h].model_dump(mode="json")) for h in selected],
        })
        if self.scope == "full":
            view["mdib_version"] = device.mdib_version
            view["all_alarms"] = stable(raw["alarms"])
            view["device_description"] = {k: raw[k] for k in
                                          ("display_name", "manufacturer", "model")}
        return view, None

    @staticmethod
    def _finite(value: Any) -> bool:
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)

    def _stamp(self) -> str:
        return datetime.fromtimestamp(self._wall(), UTC).isoformat()

    def propose(self, proposal_id: str, request: ReviewRequest, *, proposer: str,
                ttl_s: float = 60) -> dict[str, Any]:
        with self._lock:
            if not proposal_id.strip() or proposal_id in self._records:
                raise ValueError("Nonempty, unique proposal ID required")
            if not proposer.strip() or not math.isfinite(ttl_s) or not 0 < ttl_s <= 120:
                raise ValueError("Named proposer and finite TTL in (0,120] required")
            view, reason = self._view(request)
            record = {
                "proposal_id": proposal_id, "request": request.model_dump(),
                "proposer": proposer, "purpose": self._policy.purpose, "scope": self.scope,
                "proposed_at": self._stamp(), "ttl_s": ttl_s,
                "expires_at": datetime.fromtimestamp(self._wall() + ttl_s, UTC).isoformat(),
                "state": "denied" if reason else "pending_approval",
                "reason": reason or "validated_review_record_only",
                "binding": view, "binding_sha256": digest(view),
                "dry_run": True, "executed": False, "write_operations_allowed": False,
                "transitions": [{"state": "denied" if reason else "pending_approval",
                                 "reason": reason or "validated_review_record_only"}],
            }
            self._records[proposal_id] = record
            self._deadlines[proposal_id] = self._mono() + ttl_s
            return deepcopy(record)

    def get(self, proposal_id: str) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._records[proposal_id])

    def decide(self, proposal_id: str, *, action: str,
               authorization: AuthorizationContext | None) -> dict[str, Any]:
        with self._lock:
            record = self._records[proposal_id]
            if record["state"] != "pending_approval":
                return {"decision_recorded": False, "reason": "already_terminal:" + record["state"],
                        "proposal": deepcopy(record)}
            reason, state, recorded = "", "", False
            if self._mono() >= self._deadlines[proposal_id]:
                reason, state = "authorization_window_expired", "expired"
            elif authorization is None:
                reason = "missing_authorization_context"
            elif action not in {"approve", "deny"}:
                reason = "unsupported_authorization_action"
            elif action == "deny":
                reason, state, recorded = "reviewer_denied_record", "denied", True
            else:
                view, invalid = self._view(ReviewRequest.model_validate(record["request"]))
                reason = invalid or self._changed(record["binding"], view) or ""
                if self._mono() >= self._deadlines[proposal_id]:
                    reason = "authorization_window_expired"
                state, recorded = ("expired", False) if reason else ("approved", True)
                reason = reason or "review_record_approved_no_execution"
                record["decision_observation"] = view
                record["decision_observation_sha256"] = digest(view)
            if state:
                record.update(state=state, reason=reason, decided_at=self._stamp())
                if authorization is not None:
                    record["authorization"] = authorization.model_dump()
                record["transitions"].append({"state": state, "reason": reason})
            return {"decision_recorded": recorded, "reason": reason, "proposal": deepcopy(record)}

    @staticmethod
    def _changed(before: dict[str, Any], after: dict[str, Any]) -> str | None:
        for key, reason in (
            ("configuration", "configuration_changed"),
            ("identity", "provider_or_profile_instance_changed"),
            ("context", "context_changed"), ("alarm", "alarm_changed"),
            ("metrics", "metric_dependencies_changed"),
        ):
            if before.get(key) != after.get(key):
                return reason
        return None if digest(before) == digest(after) else "full_normalized_snapshot_changed"

    def export(self, proposal_id: str) -> dict[str, Any]:
        """Copy a historical review receipt, never an executable operation or credential."""
        return {
            "schema_version": "streaming-review-receipt-1", "record": self.get(proposal_id),
            "scope": "historical synthetic review only; not a device command or current-state lease",
            "authentication": "host-supplied context; not independently authenticated by this workflow",
            "dry_run": True, "executed": False, "write_operations_allowed": False,
        }

