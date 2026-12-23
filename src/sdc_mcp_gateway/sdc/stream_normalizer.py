from __future__ import annotations

from dataclasses import asdict
from typing import Any

from sdc_mcp_gateway.sdc.extractor import MdibSnapshotExtractor, _source_text_metadata
from sdc_mcp_gateway.sdc.state_store import EntityUpdate, ReportFrame, iso, source_epoch


def _value(value: Any) -> str | None:
    return None if value is None else str(getattr(value, "value", value))


def normalize_states(states: list[Any], descriptors: dict[str, Any]) -> tuple[EntityUpdate, ...]:
    extractor = MdibSnapshotExtractor()
    result: list[EntityUpdate] = []
    for state in states:
        name = type(state).__name__
        descriptor = str(state.DescriptorHandle)
        dv, sv = int(state.DescriptorVersion or 0), int(state.StateVersion or 0)
        if "MetricState" in name:
            rows = extractor._extract_metrics([state], descriptors)
            if not rows:
                continue
            metric = rows[0]
            value = getattr(state, "MetricValue", None)
            stamp = source_epoch(getattr(value, "DeterminationTime", None))
            if stamp is None:
                stamp = source_epoch(getattr(value, "StartTime", None))
            quality = getattr(value, "MetricQuality", None)
            metric.timestamp = iso(stamp) if stamp is not None else "unknown"
            metric.validity = _value(getattr(quality, "Validity", None))
            result.append(EntityUpdate("metric", descriptor, dv, sv, metric.model_dump(), stamp))
        elif "Alert" in name:
            alarm = extractor._extract_alarms([state], descriptors)[0]
            stamp = source_epoch(getattr(state, "DeterminationTime", None))
            alarm.timestamp = iso(stamp) if stamp is not None else "unknown"
            result.append(EntityUpdate("alert", descriptor, dv, sv, alarm.model_dump(), stamp))
        elif "ContextState" in name and hasattr(state, "Handle"):
            handle = str(state.Handle)
            result.append(EntityUpdate("context", handle, dv, sv, {
                "handle": handle, "descriptor_handle": descriptor, "type": name,
                "association": _value(getattr(state, "ContextAssociation", None)),
            }, source_epoch(getattr(state, "BindingStartTime", None))))
        elif "MdsState" in name:
            container = descriptors.get(descriptor)
            coded = getattr(container, "Type", None)
            label = getattr(coded, "SymbolicCodeName", None)
            texts = _source_text_metadata(container)
            if label or texts:
                result.append(EntityUpdate("metadata", descriptor, dv, sv, {
                    "descriptor_handle": descriptor, "display_name": label,
                    "type_code": getattr(coded, "Code", None),
                    "type_coding_system": getattr(coded, "CodingSystem", None),
                    **texts,
                    "trust": "untrusted SDC source metadata, not host authorization",
                }))
    return tuple(result)


def frame_from_message(
    client: Any, message: Any, provider: str, generation: int, kind: str,
    descriptors: dict[str, Any], received_at: float, received_mono: float,
    wire_sha256: str,
) -> ReportFrame:
    classes = {"metric": "EpisodicMetricReport", "alert": "EpisodicAlertReport",
               "context": "EpisodicContextReport"}
    cls = getattr(client.sdc_definitions.data_model.msg_types, classes[kind])
    report = cls.from_node(message.p_msg.msg_node)
    states = [s for part in report.ReportPart for s in part.values_list]
    version = message.mdib_version_group
    return ReportFrame(
        provider, generation, str(version.sequence_id), version.instance_id,
        int(version.mdib_version), kind, normalize_states(states, descriptors),
        received_at, received_mono, wire_sha256,
    )


def frame_record(frame: ReportFrame) -> dict[str, Any]:
    return asdict(frame)

