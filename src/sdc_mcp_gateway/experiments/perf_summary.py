from __future__ import annotations

import gzip
from collections.abc import Iterator
import json
import math
from pathlib import Path
import statistics
from typing import Any


def quantiles(values: list[float], *, minimum_p99: int = 1000) -> dict[str, Any]:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values)
    def q(fraction: float) -> float:
        return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]
    return {"n": len(ordered), "p50": statistics.median(ordered), "p95": q(.95),
            "p99": q(.99) if len(ordered) >= minimum_p99 else None, "max": ordered[-1]}


def lines(path: Path) -> Iterator[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def summarize_run(root: Path) -> dict[str, Any]:
    meta: dict[str, Any] = json.loads((root / "run.json").read_text("utf-8"))
    if meta.get("environment_interruptions"):
        return meta | {"status": "interrupted", "not_for_performance_comparison": True}
    if "measurement_start_ns" not in meta:
        return meta | {"status": "startup_failed", "reads": {"attempted": 0, "succeeded": 0}}
    if "measurement_end_ns" not in meta:
        return meta | {"status": "measurement_failed", "reason": "measurement_did_not_finish"}
    start, end = meta["measurement_start_ns"], meta["measurement_end_ns"]
    latency, parsed, available = [], [], 0
    errors: dict[str, int] = {}
    seen: dict[tuple[str, str, int], float] = {}
    left_censored = 0
    source_observation, receipt_observation = [], []
    attempts, bytes_returned = 0, 0
    for row in lines(root / "client-reads.jsonl.gz"):
        if row["phase"] != "measurement":
            continue
        attempts += 1
        if row["error"]:
            errors[row["error"]] = errors.get(row["error"], 0) + 1
            continue
        latency.append((row["t1_ns"] - row["t0_ns"]) / 1e6)
        parsed.append(row["json_parse_ns"] / 1e6)
        bytes_returned += row["payload_bytes"]
        available += row["provider_status"] == "connected"
        key = (row["device"], row["sequence_id"], row["state_version"])
        if key not in seen and row["source_age_ms"] is not None:
            seen[key] = row["source_age_ms"]
            if row["source_epoch_ns"] < meta["measurement_start_wall_ns"]:
                left_censored += 1
            else:
                source_observation.append(row["source_age_ms"])
                if row["receipt_age_ms"] is not None:
                    receipt_observation.append(row["receipt_age_ms"])
    durations: dict[str, list[float]] = {}
    span_errors: dict[str, int] = {}
    callback_apply, wire_reports, accepted_reports, disconnected = [], 0, 0, 0
    soap_samples, health = 0, {}
    if (root / "gateway-events.jsonl.gz").exists():
        for row in lines(root / "gateway-events.jsonl.gz"):
            if "sample_soap_xml" in row:
                soap_samples += 1
            if row["event"] == "final_store_statistics":
                health = row["providers"]
            t = row.get("t_ns", row.get("t0_ns", 0))
            if not start <= t < end:
                continue
            if row["event"] == "span":
                if row["error"] is None:
                    durations.setdefault(row["stage"], []).append((row["t1_ns"] - row["t0_ns"]) / 1e6)
            elif row["event"] == "resource_read":
                durations.setdefault("resource_read_server_including_json", []).append(
                    (row["t1_ns"] - row["t0_ns"]) / 1e6)
                for name, value in row["stages_ns"].items():
                    durations.setdefault(name, []).append(value / 1e6)
            elif row["event"] == "wire_report":
                wire_reports += 1
            elif row["event"] == "delivery" and row["outcome"]["accepted"]:
                accepted_reports += 1
                callback_apply.append((row["t_ns"] / 1e9 - row["frame"]["received_mono"]) * 1000)
            elif row["event"] == "disconnected":
                disconnected += 1
    # Startup spans are recorded separately: intervals overlap and must not be summed.
    cold: dict[str, list[float]] = {}
    for row in lines(root / "gateway-events.jsonl.gz"):
        if row["event"] == "span" and row["error"] is not None:
            span_errors[row["stage"]] = span_errors.get(row["stage"], 0) + 1
        if row["event"] == "span" and row["t0_ns"] < meta["initialized_ns"] and row["error"] is None:
            cold.setdefault(row["stage"], []).append((row["t1_ns"] - row["t0_ns"]) / 1e6)
    resource_rows = list(lines(root / "process-samples.jsonl.gz"))
    measurement_samples = [r for r in resource_rows if start <= r["t_ns"] <= end]
    process_metrics = {}
    for group in ("gateway", "providers", "client"):
        series = []
        for row in measurement_samples:
            samples = [s for s in row["groups"].get(group, []) if "error" not in s]
            if samples:
                series.append((row["t_ns"], sum(s["cpu_ns"] for s in samples),
                               sum(s["working_set_bytes"] for s in samples)))
        cpu = []
        for a, b in zip(series, series[1:]):
            if b[0] > a[0] and b[1] >= a[1]:
                cpu.append((b[1] - a[1]) / (b[0] - a[0]) * 100)
        process_metrics[group] = {
            "cpu_percent_one_core": quantiles(cpu), "working_set_bytes": quantiles([r[2] for r in series]),
        }
    seconds = (end - start) / 1e9
    return {
        "schema_version": "ir5-run-summary-1", "status": "completed",
        "backend": meta["backend"], "providers": meta["providers"], "readers": meta["readers"],
        "repetition": meta["repetition"], "duration_s": seconds, "warmup_s": meta["warmup_s"],
        "reads": {"attempted": attempts, "succeeded": len(latency), "failed": attempts - len(latency),
                  "errors": errors, "available_state_reads": available},
        "throughput_successful_reads_s": len(latency) / seconds,
        "payload_bytes": bytes_returned, "mcp_roundtrip_ms": quantiles(latency),
        "client_json_parse_ms": quantiles(parsed),
        "source_to_first_observed_mcp_ms": quantiles(source_observation),
        "left_censored_source_versions_excluded": left_censored,
        "receipt_to_first_observed_mcp_ms": quantiles(receipt_observation),
        "callback_to_cache_apply_ms": quantiles(callback_apply),
        "warm_stages_ms": {k: quantiles(v) for k, v in durations.items()},
        "cold_spans_ms": {k: quantiles(v) for k, v in cold.items()},
        "gateway_span_errors_all_phases": span_errors,
        "gateway_cold_launch_initialize_ms": (meta["initialized_ns"] - meta["gateway_launch_ns"]) / 1e6,
        "wire_reports_measurement": wire_reports, "accepted_reports_measurement": accepted_reports,
        "disconnect_events_measurement": disconnected, "soap_samples_retained": soap_samples,
        "final_store_statistics": health, "process_metrics": process_metrics,
        "source_sampling_note": "First successful polled observation per provider/epoch/state version; not each read an independent update.",
        "quantile_note": "Nearest rank p95/p99; p99 omitted below 1000 observations. Stages overlap.",
    }

