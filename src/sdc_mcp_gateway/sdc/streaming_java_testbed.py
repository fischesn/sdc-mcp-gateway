from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile
from typing import Any
from lxml import etree as ET

from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.streaming_resources import StreamingResourceRegistry
from sdc_mcp_gateway.sdc.sdcri_testbed import (
    SDCriTestbedConfig, _start_provider, _stop_provider, _write_mutual_tls_material,
)
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer
from sdc_mcp_gateway.sdc.streaming_testbed import Trace, wait_for


def run_java(java: Path, classpath: Path, output: Path) -> dict[str, Any]:
    """Independent Java wire reports; explicit one-concept MDIB overlay, no Java source patch."""
    from sdc11073.certloader import mk_ssl_contexts_from_folder

    output.mkdir(parents=True, exist_ok=False)
    original = classpath.resolve().parents[2] / "glue-examples/src/main/resources/provider1/mdib.xml"
    if not original.is_file():
        raise FileNotFoundError("SDCri source MDIB required beside resolved classpath")
    pm = "http://standards.ieee.org/downloads/11073/11073-10207-2017/participant"
    root = ET.fromstring(original.read_bytes())
    metric = next(m for m in root.iter(f"{{{pm}}}Metric") if m.get("Handle") == "numeric.ch1.vmd0")
    coding, unit = metric.find(f"{{{pm}}}Type"), metric.find(f"{{{pm}}}Unit")
    assert coding is not None and unit is not None
    coding.attrib.update({"Code": "147842", "CodingSystem": "urn:oid:1.2.840.10004.1.1.1.0.0.1"})
    unit.attrib.update({"Code": "/min", "CodingSystem": "http://unitsofmeasure.org"})
    overlay_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    (output / "original-java-mdib.xml").write_bytes(original.read_bytes())
    (output / "declared-java-mdib.xml").write_bytes(overlay_bytes)
    trace = Trace(output / "trace.jsonl")
    consumer: StreamingSdcConsumer | None = None
    process: Any = None
    handle: Any = None
    checks: list[dict[str, Any]] = []
    error: str | None = None
    with tempfile.TemporaryDirectory(prefix="ir3-java-") as directory:
        temp = Path(directory)
        provider_tls, consumer_tls = _write_mutual_tls_material(
            temp / "tls", "127.0.0.1", b"sdcri-cross-stack", consumer_listener=True,
        )
        overlay = temp / "overlay"
        (overlay / "provider1").mkdir(parents=True)
        (overlay / "provider1/mdib.xml").write_bytes(overlay_bytes)
        config = SDCriTestbedConfig(
            java_path=java, classpath_path=classpath,
            mapping_path=Path("config/informatics-ir2/mapping.json"),
            output_path=output / "unused.json", local_ip="127.0.0.1", repetitions=1,
            resource_overlay=overlay, profile_id="ir3-java-one-concept",
            report_interval_ms=1000,
        )
        try:
            log = temp / "provider.log"
            process, handle = _start_provider(config, provider_tls, "sdcri-cross-stack", log)

            def address() -> str | None:
                text = log.read_text("utf-8", errors="replace")
                if process.poll() is not None:
                    raise RuntimeError("Java provider exited: " + text[-2000:])
                ports = re.findall(r"\{127\.0\.0\.1:(\d+)\}", text)
                if f"Device {config.provider_epr} (Provider Example Unit) is running" in text and ports:
                    return "https://127.0.0.1:" + str(ports[-1]) + "/" + config.provider_epr.removeprefix("urn:uuid:")
                return None

            endpoint = wait_for(address, 60)
            consumer = StreamingSdcConsumer(
                {config.provider_epr: "ir3-java-one-concept"},
                endpoints={config.provider_epr: [endpoint]},
                ssl_context_container=mk_ssl_contexts_from_folder(consumer_tls),
                stale_after_s=5, resync_interval_s=2, trace=trace.emit,
                socket_timeout_s=10,
            )
            registry = StreamingResourceRegistry(consumer, load_mapping(config.mapping_path))
            uri = "sdc://devices/" + config.provider_epr.removeprefix("urn:uuid:") + "/state"
            consumer.start()
            wait_for(lambda: consumer.store.statistics(config.provider_epr)["connected"], 30)

            def hr() -> dict[str, Any] | None:
                rows = registry.read(uri).data["metrics"]
                return next((m for m in rows if m["handle"] == "numeric.ch1.vmd0"
                             and m["value"] is not None), None)

            before = wait_for(hr)
            value = float(before["value"])
            def progressed() -> bool:
                candidate = hr()
                return candidate is not None and float(candidate["value"]) > value
            wait_for(progressed, 12)
            wait_for(lambda: {r.get("kind") for r in trace.snapshot()
                              if r["event"] == "wire_report"} >= {"metric", "alert"}, 12)
            after = hr()
            assert after is not None
            checks = [
                {"name": "independent_java_metric_and_alert_reports", "passed": True},
                {"name": "qualified_java_heart_rate_updates", "passed":
                    after["semantic_name"] == "heart_rate" and after["unit"] == "/min"
                    and after["state_metadata"]["state_version"]
                    > before["state_metadata"]["state_version"]},
            ]
            (output / "state.json").write_text(json.dumps(registry.read(uri).data, indent=2),
                                               encoding="utf-8")
        except Exception as exc:
            error = str(exc)
            (output / "startup-diagnostic.log").write_text(
                log.read_text("utf-8", errors="replace"), encoding="utf-8",
            )
        finally:
            if consumer is not None:
                consumer.close()
            if process is not None and handle is not None:
                _stop_provider(process, handle)
    result = {
        "schema_version": "ir3-java-subscription-1",
        "status": "ok" if error is None and all(c["passed"] for c in checks) else "failed",
        "checks": checks, "error": error,
        "original_mdib_sha256": hashlib.sha256(original.read_bytes()).hexdigest(),
        "overlay_mdib_sha256": hashlib.sha256(overlay_bytes).hexdigest(),
        "trace_sha256": hashlib.sha256((output / "trace.jsonl").read_bytes()).hexdigest()
        if (output / "trace.jsonl").exists() else None,
        "scope": "unmodified SDCri 7.0.0; declared one-code/unit overlay; no clinical device",
        "excluded_claims": ["Java context update", "Java outage recovery", "all_24_streaming_concepts"],
    }
    (output / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    import argparse
    import logging
    parser = argparse.ArgumentParser()
    parser.add_argument("--java", type=Path, required=True)
    parser.add_argument("--classpath", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    result = run_java(args.java, args.classpath, args.output)
    print(json.dumps(result), flush=True)
    if result["status"] != "ok":
        raise SystemExit(1)

