from __future__ import annotations

from typing import Literal

from sdc_mcp_gateway.models import (
    DeviceSnapshot, FreshnessState, MappedMetric, MappingDocument, MappingEntry, MappingState,
)

MappingBasis = Literal["qualified_code", "scoped_handle", "legacy_code"]


class SdcMieMapper:
    """Source-preserving mapping; schema 1.0 remains an explicitly legacy code table."""

    def __init__(self, mapping: MappingDocument) -> None:
        self.mapping = mapping
        self._legacy = mapping.schema_version == "1.0"
        self._by_code = mapping.by_code() if self._legacy else {}
        self._by_coding = mapping.by_coding()
        self._by_handle = mapping.by_scoped_handle()

    def map_metric(
        self,
        metric_handle: str,
        metric_code: str | None,
        value: object,
        unit: str | None,
        timestamp: str,
        validity: str | None = None,
        freshness: FreshnessState = "fresh",
        unsupported: bool = False,
        *,
        coding_system: str | None = None,
        coding_system_version: str | None = None,
        unit_coding_system: str | None = None,
        unit_coding_system_version: str | None = None,
        provider_id: str | None = None,
        profile_id: str | None = None,
    ) -> MappedMetric:
        def finish(
            state: MappingState, reason: str, entry: MappingEntry | None = None,
            basis: MappingBasis | None = None,
        ) -> MappedMetric:
            mapped = state == "mapped"
            return MappedMetric(
                handle=metric_handle, code=metric_code,
                coding_system=coding_system, coding_system_version=coding_system_version,
                provider_id=provider_id, profile_id=profile_id,
                value=value,  # type: ignore[arg-type]
                unit=unit, unit_coding_system=unit_coding_system,
                unit_coding_system_version=unit_coding_system_version,
                observed_unit=unit, timestamp=timestamp, validity=validity, freshness=freshness,
                semantic_name=entry.semantic_name if mapped and entry else None,
                label=entry.label if mapped and entry else None,
                safety_class=entry.safety_class if mapped and entry else None,
                description=entry.description if mapped and entry else None,
                mapped=mapped, mapping_state=state, mapping_reason=reason,
                mapping_entry_code=entry.code if entry else None,
                mapping_entry_coding_system=entry.coding_system if entry else None,
                mapping_basis=basis if mapped else None,
            )

        # Extraction capability wins over coincidental identity matches.
        if unsupported:
            return finish("unsupported", "extractor marked element unsupported")
        code_entry = (
            self._by_code.get(metric_code or "") if self._legacy
            else self._by_coding.get((coding_system, coding_system_version, metric_code or ""))
        )
        handle_entry = (
            self._by_handle.get((provider_id, profile_id, metric_handle))
            if provider_id is not None and profile_id is not None else None
        )
        if handle_entry is not None and metric_code is not None and code_entry is not handle_entry:
            return finish("conflicting", "scoped handle contradicts the supplied code/namespace/version")
        entry = code_entry or (handle_entry if metric_code is None else None)
        if entry is None:
            return finish("unmapped", "no qualified code or configured provider/profile handle match")
        if entry.unit is not None and unit is None:
            return finish("unsupported", "source unit is missing; configured unit was not imputed", entry)
        if self._legacy:
            if entry.unit is not None and unit != entry.unit:
                return finish(
                    "conflicting", f"observed unit {unit!r} differs from mapped unit {entry.unit!r}",
                    entry,
                )
            return finish(
                "mapped", "legacy unqualified research code table; not a validated MDC interpretation",
                entry, "legacy_code",
            )
        accepted_units = {
            (entry.unit_coding_system, entry.unit_coding_system_version, entry.unit),
            *((a.coding_system, a.coding_system_version, a.code) for a in entry.unit_aliases),
        }
        if unit_coding_system is None:
            return finish("unsupported", "source unit namespace is missing", entry)
        if (unit_coding_system, unit_coding_system_version, unit) not in accepted_units:
            return finish("conflicting", "source unit/namespace/version differs from declared units", entry)
        return finish(
            "mapped", "qualified identity and explicit unit representation; raw value/unit unchanged",
            entry, "qualified_code" if code_entry else "scoped_handle",
        )

    def map_device_metrics(self, device: DeviceSnapshot) -> list[MappedMetric]:
        return [
            self.map_metric(
                metric_handle=m.handle, metric_code=m.code, value=m.value, unit=m.unit,
                timestamp=m.timestamp, validity=m.validity, freshness=m.freshness,
                unsupported=bool(m.raw.get("unsupported", False)),
                coding_system=m.coding_system, coding_system_version=m.coding_system_version,
                unit_coding_system=m.unit_coding_system,
                unit_coding_system_version=m.unit_coding_system_version,
                provider_id=device.provider_epr or device.device_id, profile_id=device.profile_id,
            )
            for m in device.metrics
        ]
