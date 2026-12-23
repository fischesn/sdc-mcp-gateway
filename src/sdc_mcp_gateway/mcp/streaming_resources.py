from __future__ import annotations

from typing import Any

from sdc_mcp_gateway.mcp.resources import ResourceDescriptor, ResourceRegistry
from sdc_mcp_gateway.models import MappingDocument, ResourcePayload
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer


class StreamingResourceRegistry(ResourceRegistry):
    """Capture a fresh immutable local view for each resource read, without SDC I/O."""

    def __init__(self, consumer: StreamingSdcConsumer, mapping: MappingDocument) -> None:
        self.consumer = consumer
        super().__init__(consumer.get_snapshots(), mapping)

    def list_resource_descriptors(self) -> list[ResourceDescriptor]:
        result = super().list_resource_descriptors()
        for device_id in sorted(self.devices):
            for section, description in {
                "state": "One provider cache view with explicit report/element versions; not global atomicity.",
                "history": "Bounded source- and receipt-stamped accepted event history.",
            }.items():
                result.append(ResourceDescriptor(
                    uri=f"sdc://devices/{device_id}/{section}", name=section + " for " + device_id,
                    description=description,
                ))
        return result

    def read(self, uri: str) -> ResourcePayload:
        snapshots = self.consumer.get_snapshots()
        captured = ResourceRegistry(snapshots, self.mapping)
        devices = {s.device_id: s for s in snapshots}
        if uri == "sdc://resources":
            return self._payload(uri, [d.model_dump() for d in self.list_resource_descriptors()])
        if uri == "sdc://health":
            payload = captured.read(uri)
            payload.data["streaming"] = True
            payload.data["history_limit"] = self.consumer.store.history_limit
            payload.data["scope"] = "per_provider_cache; no global/cross_report atomicity"
            return payload
        parts = uri.removeprefix("sdc://").split("/")
        if len(parts) == 3 and parts[0] == "devices" and parts[1] in devices:
            device = devices[parts[1]]
            if parts[2] == "history":
                return self._payload(uri, self.consumer.store.history(device.provider_epr or ""))
            mapped = [m.model_dump() | {"state_metadata": raw.raw.get("stream", {})}
                      for m, raw in zip(self.mapper.map_device_metrics(device), device.metrics,
                                        strict=True)]
            if parts[2] == "metrics":
                return self._payload(uri, mapped)
            if parts[2] == "state":
                data: dict[str, Any] = device.model_dump()
                data["metrics"] = mapped
                return self._payload(uri, data)
        return captured.read(uri)

    def close(self) -> None:
        self.consumer.close()

