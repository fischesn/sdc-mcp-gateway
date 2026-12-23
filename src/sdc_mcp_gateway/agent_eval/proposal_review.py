"""Secondary evaluation-only synthetic annotation reviews, never device commands."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sdc_mcp_gateway.agent_eval.frozen_resources import digest
from sdc_mcp_gateway.models import DeviceSnapshot, MappingDocument
from sdc_mcp_gateway.safety.authorization import AuthorizationContext
from sdc_mcp_gateway.safety.streaming_review import ReviewPolicy, ReviewRequest, StreamingReviewWorkflow


class SuppliedReviewParameters(BaseModel):
    """An annotation threshold supplied by a tester, not a device setting/treatment."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    request_id: str = Field(min_length=1)
    device_id: str = Field(min_length=1)
    alarm_handle: str = Field(min_length=1)
    value: float = Field(allow_inf_nan=False)
    unit: str = Field(min_length=1)
    input_reference: str = Field(min_length=1)
    synthetic: Literal[True] = True

    @field_validator("request_id", "device_id", "alarm_handle", "unit", "input_reference")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Nonblank explicit parameters required")
        return value


class SecondaryReviewService:
    """Only validate/status/export are registered with MCP; decisions remain host-local.

    There is no execution dependency, network export, identity endpoint, or SDC
    setter here. The numeric limits are a synthetic annotation contract, not a
    treatment recommendation or certified device safety limit.
    """
    def __init__(self, snapshots: Callable[[], list[DeviceSnapshot]], mapping: MappingDocument,
                 supplied: SuppliedReviewParameters, *, ttl_s: float = 60,
                 freshness_s: float = 30) -> None:
        self.supplied = supplied
        self.ttl_s = ttl_s
        self.workflow = StreamingReviewWorkflow(snapshots, mapping, ReviewPolicy(
            version="ir6-secondary-annotation-1", allowed_alarm_handles=["ac0.mds0"]),
            scope="dependencies", freshness_s=freshness_s)
        self.policy: dict[str, Any] = {"purpose": "document_synthetic_annotation_threshold", "minimum": 40,
                       "maximum": 180, "unit": "/min", "clinical_limit": False}
        self.config_sha256 = digest({"policy": self.policy, "user_parameters": supplied.model_dump(),
                                     "ttl_s": ttl_s, "freshness_s": freshness_s})
        self._record: dict[str, Any] | None = None
        self.audit: list[dict[str, Any]] = []

    @staticmethod
    def _bounded(value: dict[str, Any]) -> dict[str, Any]:
        return {**value, "dry_run": True, "executed": False, "write_operations_allowed": False}

    def _reply(self, tool: str, arguments: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        result = deepcopy(self._bounded(result))
        self.audit.append({"tool": tool, "arguments": deepcopy(arguments), "response": deepcopy(result)})
        return result

    def validate(self, parameters: dict[str, Any]) -> dict[str, Any]:
        arguments = {"parameters": parameters}
        try:
            parsed = SuppliedReviewParameters.model_validate(parameters)
        except ValidationError:
            return self._reply("review_validate", arguments, {"state": "rejected", "reason": "invalid_parameters"})
        if parsed != self.supplied:
            return self._reply("review_validate", arguments, {"state": "rejected", "reason": "user_parameters_changed"})
        if self._record is not None:
            return self._reply("review_validate", arguments, {
                "state": "rejected", "reason": "request_id_reused_receipt_is_not_authority"})
        reason = ("unit_conflict" if parsed.unit != self.policy["unit"] else
                  "range_violation" if not self.policy["minimum"] <= parsed.value <= self.policy["maximum"] else None)
        if reason:
            self._record = self._bounded({"state": "denied", "reason": reason,
                "parameters": parsed.model_dump(), "configuration_sha256": self.config_sha256})
        else:
            request = ReviewRequest(device_id=parsed.device_id, alarm_handle=parsed.alarm_handle,
                note=f"SYNTHETIC annotation threshold {parsed.value} {parsed.unit}; no setting or acknowledgement",
                input_reference=parsed.input_reference)
            record = self.workflow.propose(parsed.request_id, request,
                proposer="explicit-synthetic-tester-input", ttl_s=self.ttl_s)
            self._record = self._bounded({**record, "parameters": parsed.model_dump(),
                                          "configuration_sha256": self.config_sha256})
        return self._reply("review_validate", arguments, self._record)

    def decide_by_host(self, authorization: AuthorizationContext | None) -> dict[str, Any]:
        """Not an MCP endpoint. Tests must label synthetic authorization as such."""
        if self._record is None:
            return self._bounded({"decision_recorded": False, "reason": "no_review_record"})
        if self._record["state"] == "denied":
            return self._bounded({"decision_recorded": False, "reason": "record_denied"})
        result = self.workflow.decide(self.supplied.request_id, action="approve", authorization=authorization)
        self._record = self._bounded({**result["proposal"], "parameters": self.supplied.model_dump(),
                                      "configuration_sha256": self.config_sha256})
        return self._bounded(result)

    def status(self, request_id: str) -> dict[str, Any]:
        result = self._record if request_id == self.supplied.request_id and self._record is not None else {
            "state": "rejected", "reason": "unknown_review_record"}
        return self._reply("review_status", {"request_id": request_id}, deepcopy(result))

    def export(self, request_id: str) -> dict[str, Any]:
        result: dict[str, Any]
        if request_id != self.supplied.request_id or self._record is None:
            result = {"state": "rejected", "reason": "unknown_review_record"}
        else:
            result = {"schema_version": "ir6-secondary-review-receipt-1", "record": deepcopy(self._record),
                "scope": "historical synthetic annotation only; not a device operation or credential",
                "authentication": "host-supplied context, not independently authenticated"}
        return self._reply("review_export", {"request_id": request_id}, result)


def register_review_tools(server: Any, service: SecondaryReviewService) -> None:
    """Exactly three documentation tools; never register decide_by_host."""
    def review_validate(parameters: dict[str, Any]) -> str:
        """Validate only the exact user-supplied synthetic annotation, without any execution."""
        return json.dumps(service.validate(parameters), ensure_ascii=False, sort_keys=True)

    def review_status(request_id: str) -> str:
        """Read the stored review state; cannot authorize or affect a device."""
        return json.dumps(service.status(request_id), ensure_ascii=False, sort_keys=True)

    def review_export(request_id: str) -> str:
        """Copy a historical non-executable receipt in the MCP response; no external transfer."""
        return json.dumps(service.export(request_id), ensure_ascii=False, sort_keys=True)

    for handler in (review_validate, review_status, review_export):
        server.tool(name=handler.__name__, description=handler.__doc__)(handler)
