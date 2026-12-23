from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
from typing import Any, TextIO, cast
import uuid

import anyio
from pydantic import AnyUrl

from sdc_mcp_gateway.experiments.perf_instrumentation import EventLog
from sdc_mcp_gateway.experiments.perf_summary import summarize_run
from sdc_mcp_gateway.experiments.win_metrics import process_sample, uptime_clocks
from sdc_mcp_gateway.sdc.sdcri_testbed import (
    SDCriTestbedConfig, _start_provider, _stop_provider, _write_mutual_tls_material,
)
from sdc_mcp_gateway.sdc.streaming_testbed import wait_for

ROOT = Path(__file__).resolve().parents[3]
TARGET = "numeric.ch1.vmd0"


def save(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def endpoint_from_log(path: Path, epr: str) -> str | None:
    text = path.read_text("utf-8", errors="replace")
    ports: list[str] = re.findall(r"\{127\.0\.0\.1:(\d+)\}", text)
    if f"Device {epr} (Provider Example Unit) is running" in text and ports:
        return "https://127.0.0.1:" + ports[-1] + "/" + epr.removeprefix("urn:uuid:")
    return None


def stop_python_provider(process: Any, meta: dict[str, Any]) -> None:
    """Bounded teardown of this exact synthetic provider tree, after all measured logs close."""
    if process.poll() is not None:
        return
    try:
        process.communicate("\n", timeout=10)
        meta["provider_cleanup_forced"] = False
    except subprocess.TimeoutExpired:
        # Popen retains this process handle; the PID cannot be reused underneath it.
        subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                       capture_output=True, check=False)
        process.wait(timeout=10)
        meta["provider_cleanup_forced"] = True


class Sampler:
    def __init__(self, output: Path, provider_pids: list[int]):
        self.output, self.provider_pids = output, provider_pids
        self.stop = Event()
        self.interruptions: list[dict[str, Any]] = []
        self.log = EventLog(output / "process-samples.jsonl.gz")
        self.thread = Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self) -> None:
        initial_clocks = uptime_clocks()
        initial_offset = initial_clocks["uptime_ns"] - initial_clocks["awake_ns"]
        while not self.stop.is_set():
            clocks = uptime_clocks()
            sleep_increase = clocks["uptime_ns"] - clocks["awake_ns"] - initial_offset
            if sleep_increase > 500_000_000:
                self.interruptions.append({"reason": "system_suspend_detected",
                                           "sleep_increase_ns": sleep_increase})
                self.stop.set()
            groups = {"providers": [process_sample(p) for p in self.provider_pids],
                      "client": [process_sample(os.getpid())], "gateway": []}
            path = self.output / "gateway-process.json"
            try:
                if path.exists():
                    groups["gateway"] = [process_sample(json.loads(path.read_text("utf-8"))["pid"])]
            except (ValueError, OSError):
                pass  # concurrent metadata write; the next sample retries and remains explicit
            self.log.emit({"t_ns": time.perf_counter_ns(), "groups": groups, "uptime_clocks": clocks})
            self.stop.wait(1)

    def close(self) -> None:
        self.stop.set()
        self.thread.join(10)
        self.log.close()


async def client_phase(config: Path, output: Path, meta: dict[str, Any]) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    readlog = EventLog(output / "client-reads.jsonl.gz")
    stderr = (output / "gateway-stderr.log").open("w", encoding="utf-8")
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sdc_mcp_gateway.sdc.perf_gateway", "--config", str(config)],
        cwd=str(ROOT),
    )
    meta["gateway_launch_ns"] = time.perf_counter_ns()
    try:
        async with stdio_client(parameters, errlog=cast(TextIO, stderr)) as streams:
            async with ClientSession(
                streams[0], streams[1], read_timeout_seconds=timedelta(seconds=meta["initialization_timeout_s"]),
            ) as session:
                initialized = await session.initialize()
                meta["initialized_ns"] = time.perf_counter_ns()
                meta["mcp_protocol"] = initialized.protocolVersion
                resources = await session.list_resources()
                tools = await session.list_tools()
                uris = sorted(str(r.uri) for r in resources.resources if str(r.uri).endswith("/state"))
                if len(uris) != meta["providers"] or tools.tools:
                    raise AssertionError("Wrong provider/resource count or tool exposure")
                meta["resource_count"] = len(resources.resources)
                meta["tool_count"] = len(tools.tools)

                async def workload(phase: str, seconds: float) -> None:
                    cutoff = time.perf_counter_ns() + int(seconds * 1e9)
                    async def reader(worker: int) -> None:
                        counter = 0
                        while time.perf_counter_ns() < cutoff:
                            uri = uris[(worker + counter * meta["readers"]) % len(uris)]
                            counter += 1
                            t0 = time.perf_counter_ns()
                            row: dict[str, Any] = {
                                "phase": phase, "worker": worker, "sequence": counter, "uri": uri,
                                "t0_ns": t0, "error": None, "json_parse_ns": 0,
                            }
                            try:
                                with anyio.fail_after(10):
                                    response = await session.read_resource(AnyUrl(uri))
                                t1, wall = time.perf_counter_ns(), time.time_ns()
                                text = getattr(response.contents[0], "text")
                                raw = json.loads(text)["data"]
                                done = time.perf_counter_ns()
                                metric = next(m for m in raw["metrics"] if m["handle"] == TARGET)
                                state = metric["state_metadata"]
                                if not uri.endswith("/" + raw["device_id"] + "/state"):
                                    raise AssertionError("Wrong device in resource response")
                                source = state.get("source_timestamp")
                                receipt = state.get("received_at")
                                def epoch(stamp: str | None) -> int | None:
                                    return int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1e9) \
                                        if stamp is not None and stamp != "unknown" else None
                                source_ns, receipt_ns = epoch(source), epoch(receipt)
                                row.update(
                                    t1_ns=t1, json_parse_ns=done - t1, payload_bytes=len(text.encode()),
                                    device=raw["device_id"], sequence_id=raw["sequence_id"],
                                    mdib_version=raw["mdib_version"], state_version=state["state_version"],
                                    source_epoch_ns=source_ns, received_epoch_ns=receipt_ns,
                                    source_age_ms=(wall - source_ns) / 1e6 if source_ns is not None else None,
                                    receipt_age_ms=(wall - receipt_ns) / 1e6 if receipt_ns is not None else None,
                                    provider_status=raw["provider_status"], freshness=metric["freshness"],
                                    metric_value=metric["value"],
                                )
                            except Exception as exc:
                                row.update(t1_ns=time.perf_counter_ns(), error=type(exc).__name__ + ":" + str(exc))
                            readlog.emit(row)
                    async with anyio.create_task_group() as group:
                        for worker in range(meta["readers"]):
                            group.start_soon(reader, worker)
                await workload("warmup", meta["warmup_s"])
                meta["measurement_start_ns"], meta["measurement_start_wall_ns"] = time.perf_counter_ns(), time.time_ns()
                await workload("measurement", meta["duration_s"])
                meta["measurement_end_ns"] = time.perf_counter_ns()
                # Flush/close timing logs while MCP still keeps the gateway process alive.
                save(output / "gateway-finalize-request.json", {"requested_ns": time.perf_counter_ns()})
                with anyio.fail_after(90):
                    while not (output / "gateway-finalized.json").exists():
                        await anyio.sleep(.1)
    finally:
        readlog.close()
        stderr.close()
        save(output / "run.json", meta)


def run(args: argparse.Namespace) -> dict[str, Any]:
    from sdc11073.wsdiscovery import WSDiscovery
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    eprs = [uuid.uuid5(uuid.NAMESPACE_DNS, f"ir5-{args.backend}-{i}").urn for i in range(args.providers)]
    meta: dict[str, Any] = {
        "schema_version": "ir5-run-1", "backend": args.backend, "providers": args.providers,
        "readers": args.readers, "repetition": args.repetition, "warmup_s": args.warmup,
        "duration_s": args.duration, "request_timeout_s": 10, "initialization_timeout_s": 180,
        "run_nonce": uuid.uuid4().hex,
        "p99_minimum_n": 1000, "load_mode": "closed-loop, one real stdio MCP session, no think time",
        "controller_pid": os.getpid(), "source_profile": "declared shared Java example overlay; 11 metrics, one qualified code",
    }
    handles: list[Any] = []
    java_processes: list[Any] = []
    native: Any = None
    sampler = None
    with tempfile.TemporaryDirectory(prefix="ir5-cell-") as directory:
        temp = Path(directory)
        password = "ir5-reference"
        provider_tls, consumer_tls = _write_mutual_tls_material(
            temp / "tls", "127.0.0.1", password.encode(), consumer_listener=True,
        )
        endpoints = {}
        meta["provider_launch_ns"] = time.perf_counter_ns()
        try:
            if args.backend == "python":
                config = temp / "providers.json"
                save(config, {"tls": str(provider_tls), "password": password,
                              "eprs": eprs, "mdib": str(args.mdib.resolve()), "interval_s": 1})
                handle = (output / "provider-python.log").open("w", encoding="utf-8")
                handles.append(handle)
                native = subprocess.Popen(
                    [sys.executable, "-m", "sdc_mcp_gateway.sdc.perf_provider", "--config", str(config)],
                    stdin=subprocess.PIPE, stdout=handle, stderr=subprocess.STDOUT, text=True, cwd=ROOT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                def ready() -> dict[str, list[str]] | None:
                    if native.poll() is not None:
                        raise RuntimeError("Python providers exited: " + (output / "provider-python.log").read_text("utf-8")[-3000:])
                    for line in (output / "provider-python.log").read_text("utf-8", errors="replace").splitlines():
                        try:
                            row = json.loads(line)
                            if row.get("event") == "ready":
                                meta["provider_runtime_pid"] = row["pid"]
                                return cast(dict[str, list[str]], row["providers"])
                        except ValueError:
                            pass
                    return None
                endpoints = wait_for(ready, 180)
                provider_pids = sorted({native.pid, meta["provider_runtime_pid"]})
            else:
                overlay = temp / "overlay/provider1"
                overlay.mkdir(parents=True)
                (overlay / "mdib.xml").write_bytes(args.mdib.read_bytes())
                for i, epr in enumerate(eprs):
                    config_java = SDCriTestbedConfig(
                        java_path=args.java.resolve(), classpath_path=args.classpath.resolve(),
                        mapping_path=ROOT / "config/informatics-ir2/mapping.json",
                        output_path=output / "unused.json", local_ip="127.0.0.1", provider_epr=epr,
                        resource_overlay=overlay.parent, report_interval_ms=1000,
                        waveform_interval_ms=3_600_000, java_options=("-Xms32m", "-Xmx256m"),
                    )
                    log = output / f"provider-java-{i:02d}.log"
                    process, handle = _start_provider(config_java, provider_tls, password, log)
                    java_processes.append(process)
                    handles.append(handle)
                    def java_ready() -> str | None:
                        if process.poll() is not None:
                            raise RuntimeError("Java provider exited: " + log.read_text("utf-8", errors="replace")[-3000:])
                        return endpoint_from_log(log, epr)
                    endpoints[epr] = [wait_for(java_ready, 90)]
                provider_pids = [p.pid for p in java_processes]
            meta["provider_ready_ns"] = time.perf_counter_ns()
            meta["provider_pids"] = provider_pids
            # Separate discovery preflight, not silently substituted into directed transport timings.
            discovered, discovery_error = [], None
            begun = time.perf_counter_ns()
            try:
                with WSDiscovery("127.0.0.1") as discovery:
                    discovered = [s.epr for s in discovery.search_services(timeout=1) if s.epr in eprs]
            except Exception as exc:
                discovery_error = str(exc)
            save(output / "discovery.json", {
                "attempted": True, "elapsed_ns": time.perf_counter_ns() - begun,
                "expected": eprs, "found": sorted(set(discovered)), "error": discovery_error,
                "gateway_mode": "explicit_directed_https",
            })
            config_path = temp / "gateway.json"
            save(config_path, {"tls": str(consumer_tls), "endpoints": endpoints,
                               "mapping": str((ROOT / "config/informatics-ir2/mapping.json").resolve()),
                               "startup_timeout_s": 120, "output": str(output)})
            sampler = Sampler(output, provider_pids)
            anyio.run(client_phase, config_path, output, meta)
        except Exception as exc:
            meta["error"] = type(exc).__name__ + ":" + str(exc)
        finally:
            if sampler is not None:
                sampler.close()
                meta["environment_interruptions"] = sampler.interruptions
            if native is not None:
                stop_python_provider(native, meta)
            for process, handle in zip(java_processes, handles, strict=False):
                _stop_provider(process, handle)
            for handle in handles:
                if not handle.closed:
                    handle.close()
            meta["finished_ns"] = time.perf_counter_ns()
            save(output / "run.json", meta)
    summary = summarize_run(output)
    save(output / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=["python", "java"], required=True)
    parser.add_argument("--providers", type=int, required=True)
    parser.add_argument("--readers", type=int, required=True)
    parser.add_argument("--repetition", type=int, default=1)
    parser.add_argument("--warmup", type=float, default=10)
    parser.add_argument("--duration", type=float, default=60)
    parser.add_argument("--mdib", type=Path, required=True)
    parser.add_argument("--java", type=Path)
    parser.add_argument("--classpath", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.providers < 1 or args.readers < 1 or args.warmup < 0 or args.duration <= 0:
        parser.error("Positive provider/reader/duration values required")
    if args.backend == "java" and (args.java is None or args.classpath is None):
        parser.error("Java and classpath required for Java backend")
    logging.basicConfig(level=logging.CRITICAL)
    result = run(args)
    print(json.dumps({k: result.get(k) for k in
                      ("status", "backend", "providers", "readers", "repetition", "reads",
                       "mcp_roundtrip_ms", "throughput_successful_reads_s", "error")}), flush=True)
    if result["status"] == "startup_failed":
        raise SystemExit(1)

