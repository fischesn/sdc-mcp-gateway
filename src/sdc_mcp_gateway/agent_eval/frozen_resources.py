"""Prospective IR6 session views: shared source facts, optional semantic enrichment.

This is an evaluation endpoint, not a replacement for the live gateway. Capturing
several providers does not assert a globally atomic SDC snapshot.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal

from sdc_mcp_gateway.mapping.mapper import SdcMieMapper
from sdc_mcp_gateway.mcp.resources import ResourceDescriptor
from sdc_mcp_gateway.models import DeviceSnapshot, MappingDocument, ResourcePayload

Arm = Literal["GENERIC", "FULL"]


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FrozenObservation:
    """Serialized, deep-frozen SDC observations; no task, answer or oracle fields."""

    serialized: str

    @classmethod
    def capture(
        cls, devices: list[DeviceSnapshot], histories: dict[str, list[dict[str, Any]]],
        *, captured_at: str, evaluation_time: str, window_start: str,
    ) -> FrozenObservation:
        if not devices or len({d.device_id for d in devices}) != len(devices):
            raise ValueError("Nonempty observations with unique provider identities required")
        if set(histories) != {d.device_id for d in devices}:
            raise ValueError("Each provider needs an explicit history (possibly empty)")
        # Wall-clock stamps refer to the actual source capture. No clock shifting
        # of source stamps is performed to make an old measurement look fresh.
        from sdc_mcp_gateway.sdc.state_store import source_epoch

        stamps = [source_epoch(s) for s in (window_start, evaluation_time, captured_at)]
        if any(s is None for s in stamps):
            raise ValueError("Explicit timezone-bearing observation timestamps required")
        start, end, captured = stamps
        assert start is not None and end is not None and captured is not None
        if not start <= end <= captured:
            raise ValueError("Observation window must end no later than capture")
        filtered: dict[str, list[dict[str, Any]]] = {}
        for device, rows in histories.items():
            filtered[device] = []
            for row in rows:
                received = source_epoch(row.get("received_at"))
                if received is None:
                    # state_store uses numeric epoch values for received_at.
                    raise ValueError("History entry without a valid reception timestamp")
                if start <= received <= end:
                    filtered[device].append(deepcopy(row))
        return cls(canonical({
            "schema_version": "ir6-observation-1", "captured_at": captured_at,
            "evaluation_time": evaluation_time, "window_start": window_start,
            "scope": "frozen per-provider observations; no global atomicity",
            "devices": [d.model_dump() for d in sorted(devices, key=lambda d: d.device_id)],
            "histories": filtered,
        }))

    def export(self) -> dict[str, Any]:
        return json.loads(self.serialized)  # type: ignore[no-any-return]

    @property
    def sha256(self) -> str:
        return digest(self.export())


class FrozenResourceRegistry:
    """Both arms have identical catalogues/routing and byte-equal raw subtrees.

    FULL adds a separate semantic_enrichment subtree. It never replaces source
    values, units, alarm links, quality, identifiers, or version/time information.
    """

    def __init__(self, observation: FrozenObservation, mapping: MappingDocument, arm: Arm):
        if arm not in {"GENERIC", "FULL"}:
            raise ValueError("Unknown representation arm")
        self.observation, self.arm = observation, arm
        self._source = observation.export()
        self._mapping = mapping.model_copy(deep=True)
        self._devices = {d["device_id"]: d for d in self._source["devices"]}

    def list_resource_descriptors(self) -> list[ResourceDescriptor]:
        result = [ResourceDescriptor(uri=f"sdc://{section}", name=section,
                                     description=f"Read-only frozen {section}.")
                  for section in ("health", "resources", "devices")]
        for device in sorted(self._devices):
            result.extend(ResourceDescriptor(
                uri=f"sdc://devices/{device}/{section}", name=f"{section} for {device}",
                description=f"Read-only frozen provider {section} at the declared observation window.",
            ) for section in ("state", "history"))
        return result

    def read(self, uri: str) -> ResourcePayload:
        if uri == "sdc://resources":
            data: Any = [d.model_dump() for d in self.list_resource_descriptors()]
        elif uri == "sdc://devices":
            data = [{k: d[k] for k in (
                "device_id", "provider_epr", "profile_id", "display_name", "manufacturer", "model",
                "provider_status", "sequence_id", "mdib_version", "update_sequence",
            )} for d in self._devices.values()]
        elif uri == "sdc://health":
            data = {"mode": "read-only frozen evaluation", "tools_exported": False,
                    "write_operations_allowed": False, "observation_sha256": self.observation.sha256,
                    **{k: self._source[k] for k in (
                        "captured_at", "evaluation_time", "window_start", "scope")}}
        else:
            parts = uri.removeprefix("sdc://").split("/")
            if (len(parts) != 3 or parts[0] != "devices" or parts[1] not in self._devices
                    or parts[2] not in {"state", "history"}):
                raise KeyError("Unknown frozen resource")
            device = self._devices[parts[1]]
            raw = device if parts[2] == "state" else self._source["histories"][parts[1]]
            data = {"raw": deepcopy(raw), "evaluation_time": self._source["evaluation_time"],
                    "window_start": self._source["window_start"]}
            if self.arm == "FULL" and parts[2] == "state":
                mapped = SdcMieMapper(self._mapping).map_device_metrics(
                    DeviceSnapshot.model_validate(device))
                data["semantic_enrichment"] = {
                    "mapping_version": self._mapping.version,
                    "mapping_sha256": self._mapping.source_sha256,
                    "provenance": self._mapping.provenance.model_dump(),
                    "metrics": [m.model_dump() for m in mapped],
                }
        return ResourcePayload(uri=uri, generated_at=self._source["captured_at"], data=data)


def verify_arm_parity(observation: FrozenObservation, mapping: MappingDocument) -> dict[str, Any]:
    generic = FrozenResourceRegistry(observation, mapping, "GENERIC")
    full = FrozenResourceRegistry(observation, mapping, "FULL")
    a, b = generic.list_resource_descriptors(), full.list_resource_descriptors()
    if a != b:
        raise AssertionError("Representation catalogues diverged")
    for descriptor in a:
        left, right = generic.read(descriptor.uri).model_dump(), full.read(descriptor.uri).model_dump()
        if isinstance(right["data"], dict):
            right["data"].pop("semantic_enrichment", None)
        if left != right:
            raise AssertionError("Representation source facts diverged")
    return {"equal_catalogues": True, "equal_raw_facts": True, "resources": len(a),
            "observation_sha256": observation.sha256}
