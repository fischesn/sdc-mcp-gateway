"""Per-read live cache views for the separate dynamic evaluation, no SDC SDK I/O."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sdc_mcp_gateway.agent_eval.frozen_resources import FrozenObservation, FrozenResourceRegistry
from sdc_mcp_gateway.mcp.resources import ResourceDescriptor
from sdc_mcp_gateway.models import DeviceSnapshot, MappingDocument, ResourcePayload, utc_now_iso


class LiveResourceRegistry:
    """Each read captures local state anew; not a fixed view or atomic cross-read history."""

    def __init__(self, snapshots: Callable[[], list[DeviceSnapshot]],
                 histories: Callable[[], dict[str, list[dict[str, Any]]]],
                 mapping: MappingDocument, *, arm: str, window_start: str) -> None:
        if arm not in {"GENERIC", "FULL"}:
            raise ValueError("Declared representation arm required")
        self._snapshots, self._histories, self._mapping = snapshots, histories, mapping.model_copy(deep=True)
        self.arm, self.window_start = arm, window_start
        self.captures: list[dict[str, Any]] = []

    def _registry(self) -> tuple[FrozenObservation, FrozenResourceRegistry]:
        devices = self._snapshots()
        histories = self._histories()
        now = utc_now_iso()
        view = FrozenObservation.capture(devices, histories, captured_at=now,
                                         evaluation_time=now, window_start=self.window_start)
        return view, FrozenResourceRegistry(view, self._mapping, self.arm)  # type: ignore[arg-type]

    def list_resource_descriptors(self) -> list[ResourceDescriptor]:
        return self._registry()[1].list_resource_descriptors()

    def read(self, uri: str) -> ResourcePayload:
        view, registry = self._registry()
        payload = registry.read(uri)
        if uri == "sdc://health":
            payload.data["mode"] = "live cache captured separately for each read"
            payload.data["scope"] = "per-provider cache; no cross-read, cross-report or global atomicity"
        self.captures.append({"uri": uri, "observation": view.export(),
                              "observation_sha256": view.sha256, "payload": payload.model_dump(mode="json")})
        return payload
