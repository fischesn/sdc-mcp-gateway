"""Capture a single controlled Boolean source using a fresh local HTTPS SDC provider."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
from typing import Any
from xml.etree import ElementTree as ET

from sdc_mcp_gateway.agent_eval.frozen_resources import FrozenObservation
from sdc_mcp_gateway.models import DeviceSnapshot, utc_now_iso
from sdc_mcp_gateway.sdc.family_testbed import DevelopmentProvider, write_mdib
from sdc_mcp_gateway.sdc.sdcri_testbed import _write_mutual_tls_material
from sdc_mcp_gateway.sdc.semantic_profiles import PM, XSI
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer
from sdc_mcp_gateway.sdc.streaming_provider import PASSWORD
from sdc_mcp_gateway.sdc.streaming_testbed import Trace, wait_for


def capture(output: Path, specification: dict[str, Any]) -> dict[str, Any]:
    from sdc11073.certloader import mk_ssl_contexts_from_folder
    from sdc_mcp_gateway.revision.ir7_preparation import canonical, digest

    def save(name: str, value: Any) -> None:
        with (output / name).open("x", encoding="utf-8") as stream:
            stream.write(canonical(value) + "\n")

    output.mkdir(parents=True, exist_ok=False)
    definition = {"role": "a", "name": specification["device_name"], "profile": specification["profile_id"],
                  "initial": specification["initial_metric"], "spo2": specification["spo2"],
                  "respiratory_rate": specification["respiratory_rate"]}
    mdib_path = output / "provider.xml"
    write_mdib(mdib_path, definition, "clean")
    xml = ET.parse(mdib_path)
    states = [s for s in xml.iter(f"{{{PM}}}State") if s.get(f"{{{XSI}}}type") == "pm:AlertConditionState"]
    if len(states) != 1:
        raise ValueError("One declared alarm state required")
    states[0].set("Presence", "true" if specification["initial_presence"] else "false")
    xml.write(mdib_path, encoding="utf-8", xml_declaration=True)
    trace = Trace(output / "source-trace.jsonl")
    control: DevelopmentProvider | None = None
    consumer: StreamingSdcConsumer | None = None
    errors: list[str] = []
    before = datetime.now(UTC) - timedelta(seconds=2)
    with tempfile.TemporaryDirectory(prefix="sdc-ir7-boolean-") as temporary:
        provider_tls, consumer_tls = _write_mutual_tls_material(Path(temporary), "127.0.0.1", PASSWORD.encode(), consumer_listener=True)
        try:
            control = DevelopmentProvider(mdib_path, provider_tls, output / "provider.jsonl", specification["provider_epr"])
            if any(not address.startswith("https://127.0.0.1:") for address in control.ready["x_addrs"]):
                raise ValueError("Only the loopback simulator endpoint is in scope")
            consumer = StreamingSdcConsumer({specification["provider_epr"]: specification["profile_id"]},
                endpoints={specification["provider_epr"]: control.ready["x_addrs"]},
                ssl_context_container=mk_ssl_contexts_from_folder(consumer_tls), stale_after_s=120,
                resync_interval_s=2, reconnect_delay_s=.2, trace=trace.emit)
            consumer.start()

            def observed() -> DeviceSnapshot | None:
                assert consumer is not None
                return next((d for d in consumer.get_snapshots() if d.provider_epr == specification["provider_epr"]
                             and d.provider_status == "connected"), None)

            initial = wait_for(observed)
            if next(a for a in initial.alarms if a.handle == specification["alarm_handle"]).presence is not specification["initial_presence"]:
                raise ValueError("Initial source state differs from the prospective plan")
            command = control.command("alert", presence=specification["expected_presence"])
            save("command.json", command)

            def updated() -> DeviceSnapshot | None:
                current = observed()
                if current is None or current.mdib_version != command["reply"]["mdib_version"]:
                    return None
                alarm = next(a for a in current.alarms if a.handle == specification["alarm_handle"])
                return current if alarm.presence is specification["expected_presence"] else None

            device = wait_for(updated)
            stamp = utc_now_iso()
            assert consumer is not None
            frozen = FrozenObservation.capture([device], {device.device_id: consumer.store.history(specification["provider_epr"])},
                captured_at=stamp, evaluation_time=stamp, window_start=before.isoformat().replace("+00:00", "Z"))
            save("observation.json", frozen.export())
            receipt = {"schema_version": "ir7-boolean-source-receipt-1", "provider_epr": specification["provider_epr"],
                "observation_sha256": frozen.sha256, "mdib_version": device.mdib_version,
                "command_sha256": digest(command), "source_kind": "new local HTTPS SDC simulation with real subscription",
                "gateway_write_or_model_call": False}
            save("receipt.json", receipt)
        finally:
            if consumer is not None:
                try:
                    consumer.close()
                except Exception as exc:
                    errors.append(type(exc).__name__)
            if control is not None:
                try:
                    control.close()
                except Exception as exc:
                    errors.append(type(exc).__name__)
            save("cleanup.json", {"errors": errors, "live_provider_pids": [control.process.pid]
                 if control is not None and control.process.poll() is None else []})
    if errors:
        raise RuntimeError("Boolean source cleanup failed")
    return receipt
