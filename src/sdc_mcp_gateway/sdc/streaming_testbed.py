from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Lock
import time
from typing import Any, Callable
from typing import cast

from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.streaming_resources import StreamingResourceRegistry
from sdc_mcp_gateway.sdc.sdcri_testbed import _write_mutual_tls_material
from sdc_mcp_gateway.sdc.state_store import ReportFrame
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer
from sdc_mcp_gateway.sdc.streaming_provider import EPR, PASSWORD

ROOT = Path(__file__).resolve().parents[3]


def wait_for(predicate: Callable[[], Any], timeout: float = 20) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.03)
    raise TimeoutError("Streaming test condition not reached")


class Trace:
    def __init__(self, path: Path):
        self.path, self.lock = path, Lock()
        self.rows: list[dict[str, Any]] = []

    def emit(self, row: dict[str, Any]) -> None:
        with self.lock:
            self.rows.append(row)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, sort_keys=True) + "\n")

    def snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.rows)


class DeliveryFaults:
    """Faults are injected after real validated SOAP receipt, not on the network."""
    def __init__(self, trace: Trace):
        self.lock, self.trace = Lock(), trace
        self.mode = "normal"
        self.held: ReportFrame | None = None
        self.seen = 0

    def arm(self, mode: str) -> None:
        with self.lock:
            self.mode = mode

    def __call__(self, frame: ReportFrame) -> list[ReportFrame]:
        if frame.kind != "metric" or not any(e.handle == "m.0" for e in frame.entities):
            return [frame]
        with self.lock:
            self.seen += 1
            mode = self.mode
            self.trace.emit({"event": "injection", "mode": mode, "wire_sha256": frame.wire_sha256,
                             "layer": "gateway_after_validated_soap", "at": time.time()})
            if mode == "duplicate":
                self.mode = "normal"
                return [frame, frame]
            if mode == "drop":
                self.mode = "normal"
                return []
            if mode == "hold":
                self.held, self.mode = frame, "release_reversed"
                return []
            if mode == "release_reversed":
                held, self.held, self.mode = self.held, None, "normal"
                return [frame, held] if held is not None else [frame]
            if mode == "delay":
                self.mode = "normal"
                time.sleep(0.9)
            return [frame]


class ProviderControl:
    def __init__(self, temp: Path, tls: Path, log: Path):
        self.log = log
        self.output = log.open("w", encoding="utf-8")
        self.counter = 0
        self.process = subprocess.Popen(
            [sys.executable, "-m", "sdc_mcp_gateway.sdc.streaming_provider",
             "--mdib", str((ROOT / "config/informatics-ir3/stream-monitor.xml").resolve()),
             "--tls-dir", str(tls)],
            stdin=subprocess.PIPE, stdout=self.output, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", cwd=ROOT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.ready = wait_for(lambda: next(
            (r for r in self.records() if r.get("event") == "ready"), None
        ))

    def records(self) -> list[dict[str, Any]]:
        self.output.flush()
        rows = []
        for line in self.log.read_text("utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        if self.process.poll() is not None:
            raise RuntimeError("Reference provider exited: " + self.log.read_text("utf-8", errors="replace")[-4000:])
        return rows

    def command(self, kind: str, **kwargs: Any) -> dict[str, Any]:
        self.counter += 1
        request = {"id": self.counter, "kind": kind, **kwargs}
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        row = wait_for(lambda: next((r for r in self.records() if r.get("id") == self.counter), None))
        if row.get("event") == "error":
            raise RuntimeError(row["error"])
        return cast(dict[str, Any], row)

    def close(self) -> None:
        if self.process.poll() is None:
            try:
                assert self.process.stdin is not None
                self.process.stdin.write('{"kind":"stop"}\n')
                self.process.stdin.flush()
                self.process.wait(timeout=12)
            except (OSError, subprocess.TimeoutExpired):
                self.process.terminate()
                self.process.wait(timeout=5)
        self.output.close()


def run(output: Path, smoke: bool = False) -> dict[str, Any]:
    from sdc11073.certloader import mk_ssl_contexts_from_folder

    output.mkdir(parents=True, exist_ok=False)
    trace = Trace(output / "trace.jsonl")
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    cache: StreamingSdcConsumer | None = None
    control: ProviderControl | None = None

    def check(name: str, assertion: bool, details: Any = None) -> None:
        row = {"name": name, "passed": bool(assertion), "details": details}
        checks.append(row)
        print(json.dumps(row), flush=True)
        if not assertion:
            raise AssertionError(name)

    with tempfile.TemporaryDirectory(prefix="sdc-ir3-") as directory:
        temp = Path(directory)
        provider_tls, consumer_tls = _write_mutual_tls_material(
            temp, "127.0.0.1", PASSWORD.encode(), consumer_listener=True,
        )
        try:
            control = ProviderControl(temp, provider_tls, output / "provider.jsonl")
            faults = DeliveryFaults(trace)
            cache = StreamingSdcConsumer(
                {EPR: "monitor"}, endpoints={EPR: control.ready["x_addrs"]},
                ssl_context_container=mk_ssl_contexts_from_folder(consumer_tls),
                stale_after_s=0.7, resync_interval_s=1, reconnect_delay_s=0.2,
                trace=trace.emit, delivery=faults,
            )
            registry = StreamingResourceRegistry(cache, load_mapping("config/informatics-ir2/mapping.json"))
            device_id = cache.get_snapshots()[0].device_id
            uri = f"sdc://devices/{device_id}/state"

            def state() -> dict[str, Any]:
                return cast(dict[str, Any], registry.read(uri).data)

            def metric() -> dict[str, Any]:
                return next(m for m in state()["metrics"] if m["handle"] == "m.0")

            def value_is(value: int) -> bool:
                rows = state()["metrics"]
                return bool(rows) and float(next(m for m in rows if m["handle"] == "m.0")["value"]) == value

            cache.start()
            wait_for(lambda: state()["provider_status"] == "connected")
            check("https_subscriptions_established", any(
                r["event"] == "subscribed" for r in trace.snapshot()
            ))
            check("qualified_initial_state", len(state()["metrics"]) == 6 and all(
                m["mapped"] for m in state()["metrics"]
            ))
            control.command("metric", value=81)
            wait_for(lambda: value_is(81))
            check("metric_report_to_resource", metric()["state_metadata"]["state_version"] > 0)
            control.command("alert", presence=False)
            wait_for(lambda: any(a["handle"] == "ac0.mds0" and a["presence"] is False
                                for a in state()["alarms"]))
            check("alert_report_to_resource", True)
            control.command("context", patient="synthetic-patient-one")
            wait_for(lambda: state()["context"]["patient_ref"] == "synthetic-patient-one")
            control.command("context", patient="synthetic-patient-two")
            wait_for(lambda: state()["context"]["patient_ref"] == "synthetic-patient-two")
            check("context_replacement_report_to_resource", True)
            check("alarm_source_relation_preserved", next(
                a for a in state()["alarms"] if a["handle"] == "ac0.mds0"
            )["source_metric_handles"] == ["m.0"])

            if not smoke:
                before = cache.store.statistics(EPR).get("duplicate", 0)
                faults.arm("duplicate")
                control.command("metric", value=82)
                wait_for(lambda: value_is(82))
                wait_for(lambda: cache.store.statistics(EPR).get("duplicate", 0) > before)
                check("duplicate_report_not_reapplied", True)

                seen = faults.seen
                faults.arm("hold")
                control.command("metric", value=83)
                wait_for(lambda: faults.seen > seen)
                control.command("metric", value=84)
                wait_for(lambda: value_is(84))
                wait_for(lambda: cache.store.statistics(EPR).get("old_state", 0) > 0
                         or cache.store.statistics(EPR).get("at_or_before_snapshot", 0) > 0)
                check("reordered_old_state_cannot_rollback", metric()["value"] in (84, "84"))

                seen = faults.seen
                prior_snapshots = cache.store.statistics(EPR)["full_snapshot"]
                faults.arm("drop")
                control.command("metric", value=85)
                wait_for(lambda: faults.seen > seen)
                control.command("metric", value=86)
                wait_for(lambda: value_is(86))
                wait_for(lambda: cache.store.statistics(EPR)["full_snapshot"] > prior_snapshots)
                check("missing_report_recovers_by_full_read", cache.store.statistics(EPR)["complete"])

                faults.arm("delay")
                control.command("metric", value=87)
                wait_for(lambda: value_is(87))
                check("delayed_receipt_remains_old",
                      metric()["state_metadata"]["receipt_age_ms"] >= 800,
                      metric()["state_metadata"])

                control.command("metric", value=88, time_offset_s=60)
                wait_for(lambda: value_is(88))
                check("future_source_timestamp_invalid", metric()["freshness"] == "invalid"
                      and metric()["state_metadata"]["future_timestamp"])
                control.command("metric", value=89)
                wait_for(lambda: value_is(89))
                wait_for(lambda: metric()["freshness"] == "stale", timeout=5)
                prior = cache.store.statistics(EPR)["full_snapshot"]
                wait_for(lambda: cache.store.statistics(EPR)["full_snapshot"] > prior)
                check("heartbeat_does_not_refresh_measurement_age",
                      metric()["freshness"] == "stale"
                      and metric()["state_metadata"]["source_age_ms"] > 700)

                # Independent reports can arrive concurrently; no joint clinical transaction is claimed.
                concurrent = control.command("concurrent", value=90, presence=True)
                wait_for(lambda: value_is(90) and next(
                    a for a in state()["alarms"] if a["handle"] == "ac0.mds0"
                )["presence"] is True)
                check("separate_metric_alert_updates_observed", concurrent["command"] == "concurrent",
                      "barrier-started competing provider transactions; distinct reports")
                old_epoch = state()["sequence_id"]
                old_generation = cache.store.statistics(EPR)["generation"]
                control.command("offline")
                wait_for(lambda: state()["provider_status"] == "disconnected")
                check("real_https_subscription_outage_visible",
                      state()["freshness"] == "unavailable" and metric()["freshness"] == "unavailable")
                restart = control.command("restart")
                wait_for(lambda: state()["provider_status"] == "connected"
                         and state()["sequence_id"] == restart["sequence_id"], timeout=30)
                check("automatic_reconnect_resynchronizes_new_epoch",
                      restart["sequence_id"] != old_epoch
                      and cache.store.statistics(EPR)["generation"] > old_generation)
                control.command("metric", value=91)
                wait_for(lambda: value_is(91))
                check("reports_resume_after_reconnect", True)

            history_uri = f"sdc://devices/{device_id}/history"
            history = registry.read(history_uri).data
            check("bounded_versioned_history_available", 0 < len(history) <= 128
                  and all("received_at" in row and "mdib_version" in row for row in history))
            actual_kinds = {r["kind"] for r in trace.snapshot() if r["event"] == "wire_report"}
            check("three_actual_report_families_received", actual_kinds >= {"metric", "alert", "context"},
                  sorted(actual_kinds))
            import anyio
            from sdc_mcp_gateway.sdc.streaming_mcp_probe import probe
            gateway_config = temp / "streaming-gateway.json"
            gateway_config.write_text(json.dumps({
                "sdc": {
                    "adapter": "sdc11073-stream", "provider_whitelist": [EPR],
                    "provider_profiles": {EPR: "monitor"},
                    "provider_endpoints": {EPR: control.ready["x_addrs"]},
                    "tls_dir": str(consumer_tls),
                    "stale_after_s": 5, "resync_interval_s": 2,
                },
            }), encoding="utf-8")
            mcp_result = anyio.run(probe, gateway_config, ROOT, control.command)
            (output / "mcp-probe.json").write_text(json.dumps(mcp_result, indent=2), encoding="utf-8")
            check("real_mcp_resource_update", mcp_result["passed"])
            # Save evidence before closing intentionally marks the cache unavailable.
            (output / "final-state.json").write_text(json.dumps(state(), indent=2), encoding="utf-8")
            (output / "history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")
        except Exception as exc:
            errors.append(str(exc))
            print(json.dumps({"error": str(exc)}), flush=True)
        finally:
            if cache is not None:
                try:
                    cache.close()
                except Exception as exc:
                    errors.append("close: " + str(exc))
            if control is not None:
                control.close()
    rows = trace.snapshot()
    report = {
        "schema_version": "ir3-streaming-evidence-1", "status": "failed" if errors else "ok",
        "scope": "local Python software-provider development test; not clinical validation",
        "full_matrix": not smoke, "checks": checks, "errors": errors,
        "wire_report_counts": {kind: sum(r.get("kind") == kind and r["event"] == "wire_report"
                                       for r in rows) for kind in ("metric", "alert", "context")},
        "store_statistics": cache.store.statistics(EPR) if cache else {},
        "trace_sha256": hashlib.sha256((output / "trace.jsonl").read_bytes()).hexdigest()
        if (output / "trace.jsonl").exists() else None,
        "fault_injection_layer": "gateway after genuine validated SOAP receipt",
        "outage_layer": "provider HTTPS listener and subscriptions stopped, same-address restart",
        "claims_excluded": ["physical_device", "clinical_utility", "global_atomicity",
                            "wire_packet_reordering_or_loss", "autonomous_agent"],
    }
    (output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="IR3 real-subscription development testbed")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    result = run(args.output, args.smoke)
    print(json.dumps({"status": result["status"], "checks": len(result["checks"])}), flush=True)
    if result["status"] != "ok":
        raise SystemExit(1)


if __name__ == "__main__":
    main()

