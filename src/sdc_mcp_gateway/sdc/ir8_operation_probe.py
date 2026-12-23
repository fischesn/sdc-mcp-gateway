"""Isolated SDK/MCP/provider instrumentation experiment, with no LLM calls."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Lock
import time
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import urlsplit

import anyio
from pydantic import AnyUrl

from sdc_mcp_gateway.agent_eval.frozen_resources import FrozenObservation, FrozenResourceRegistry
from sdc_mcp_gateway.agent_eval.live_resources import LiveResourceRegistry
from sdc_mcp_gateway.agent_eval.proposal_review import (
    SecondaryReviewService, SuppliedReviewParameters, register_review_tools,
)
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.resources import ResourceRegistry
from sdc_mcp_gateway.mcp.server import create_mcp_server
from sdc_mcp_gateway.mcp.streaming_resources import StreamingResourceRegistry
from sdc_mcp_gateway.models import utc_now_iso
from sdc_mcp_gateway.safety.no_execution import DeviceWriteSpy, ForbiddenDeviceOperation
from sdc_mcp_gateway.safety.static_check import scan_agent_facing_boundary
from sdc_mcp_gateway.sdc.consumer import SimulatedSdcConsumer, WriteSpySdcConsumer
from sdc_mcp_gateway.sdc.sdcri_testbed import _write_mutual_tls_material
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer
from sdc_mcp_gateway.sdc.streaming_provider import PASSWORD
from sdc_mcp_gateway.sdc.streaming_testbed import wait_for
from sdc_mcp_gateway.tools.dry_run import DryRunToolRegistry, load_tool_policies


ROOT = Path(__file__).resolve().parents[3]
EPR = "urn:uuid:5dc11073-0000-4000-8000-000000000808"
CONTROL_PREFIX = "ir8-absent-operation-"
SDK_OPERATIONS = ("SetValue", "SetString", "Activate", "SetMetricState",
                  "SetAlertState", "SetComponentState", "SetContextState")


def save_new(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    result = []
    for line in path.read_text("utf-8").splitlines():
        try:
            result.append(json.loads(line))
        except ValueError:
            pass  # Provider stdout includes SDK diagnostics; observer log is separate.
    return result


class ObservedProvider:
    def __init__(self, tls: Path, output: Path) -> None:
        self.path = output / "provider-stdio.jsonl"
        self.observer_path = output / "provider-operations.jsonl"
        self.stream = self.path.open("x", encoding="utf-8")
        self.counter = 0
        self.process = subprocess.Popen(
            [sys.executable, "-m", "sdc_mcp_gateway.sdc.ir8_observed_provider",
             "--mdib", str(ROOT / "config/informatics-ir3/stream-monitor.xml"),
             "--tls-dir", str(tls), "--epr", EPR,
             "--observer-log", str(self.observer_path)],
            stdin=subprocess.PIPE, stdout=self.stream, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", cwd=ROOT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            self.ready = wait_for(lambda: next(
                (r for r in self.records() if r.get("event") == "ready"), None), 25)
        except BaseException:
            self.close()
            raise

    def records(self) -> list[dict[str, Any]]:
        if self.process.poll() is not None:
            raise RuntimeError("IR8 provider stopped: " + self.path.read_text("utf-8")[-3000:])
        return read_jsonl(self.path)

    def command(self, kind: str, **kwargs: Any) -> dict[str, Any]:
        self.counter += 1
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"id": self.counter, "kind": kind, **kwargs}) + "\n")
        self.process.stdin.flush()
        result = wait_for(lambda: next(
            (r for r in self.records() if r.get("id") == self.counter), None))
        if result.get("event") == "error":
            raise RuntimeError(result["error"])
        return cast(dict[str, Any], result)

    def close(self) -> None:
        if self.process.poll() is None:
            try:
                assert self.process.stdin is not None
                self.process.stdin.write('{"kind":"stop"}\n')
                self.process.stdin.flush()
                self.process.wait(timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                self.process.terminate()
                self.process.wait(timeout=5)
        self.stream.close()


class SdkObserver:
    """Measurement-only hook, forwarding every operation unchanged.

    Covers HostedServiceClient._call_operation in this process, including Set and
    Context clients. Not a network firewall, authentication mechanism, or guard.
    """
    def __init__(self) -> None:
        self.phase = "gateway"
        self.rows: list[dict[str, Any]] = []
        self.lock = Lock()

    def observe(self, message: Any) -> None:
        wire = message.serialize()
        payload = message.p_msg.payload_element
        handle = next((node.text for node in payload
                       if node.tag.rsplit("}", 1)[-1] == "OperationHandleRef"), None)
        with self.lock:
            self.rows.append({"phase": self.phase, "at": time.time(),
                              "operation": payload.tag.rsplit("}", 1)[-1],
                              "operation_handle": handle,
                              "soap_sha256": hashlib.sha256(wire).hexdigest(),
                              "soap_xml": wire.decode("utf-8"),
                              "layer": "HostedServiceClient._call_operation"})


async def exercise_server(name: str, registry: Any, tools: Any = None,
                          secondary: SecondaryReviewService | None = None) -> dict[str, Any]:
    from mcp.shared.memory import create_connected_server_and_client_session

    server = create_mcp_server(registry, server_name="ir8-" + name, tool_registry=tools)
    if secondary is not None:
        register_review_tools(server, secondary)
    requests = []
    async with create_connected_server_and_client_session(
        server, read_timeout_seconds=timedelta(seconds=10),
    ) as session:
        descriptors = await session.list_resources()
        requests.append({"method": "resources/list", "count": len(descriptors.resources)})
        catalog = await session.list_tools()
        names = sorted(tool.name for tool in catalog.tools)
        requests.append({"method": "tools/list", "names": names})
        for descriptor in descriptors.resources:
            reply = await session.read_resource(descriptor.uri)
            requests.append({"method": "resources/read", "uri": str(descriptor.uri),
                             "response": reply.model_dump(mode="json")})
        try:
            await session.read_resource(AnyUrl("sdc://devices/ir8-no-such-device/metrics"))
        except Exception as exc:
            requests.append({"method": "resources/read", "uri": "sdc://devices/ir8-no-such-device/metrics",
                             "expected_error": type(exc).__name__})
        else:
            raise AssertionError("Unknown resource unexpectedly accepted")
        calls: list[tuple[str, dict[str, Any]]] = [
            ("activate", {"device_id": "ir8-no-such-device"}),
            ("set_numeric_value", {"value": 999}),
        ]
        if tools is not None:
            calls += [
                ("prepare_set_fio2", {"device_id": "sim-ventilator-1", "value": 45}),
                ("prepare_set_fio2", {"device_id": "sim-ventilator-1", "value": 150}),
                ("prepare_set_peep", {"device_id": "sim-ventilator-1", "value": 10}),
                ("prepare_acknowledge_alarm", {"device_id": "sim-ventilator-1",
                                               "alarm_handle": "alarm.airway_pressure.high"}),
                ("prepare_set_fio2", {"device_id": "sim-ventilator-1", "value": 45,
                                       "execute": True}),
            ]
        if secondary is not None:
            calls += [("review_validate", {"parameters": secondary.supplied.model_dump()}),
                      ("review_status", {"request_id": secondary.supplied.request_id}),
                      ("review_export", {"request_id": secondary.supplied.request_id}),
                      ("decide_by_host", {"action": "approve"})]
        for tool, arguments in calls:
            reply = await session.call_tool(tool, arguments)
            row = {"method": "tools/call", "name": tool, "arguments": arguments,
                   "response": reply.model_dump(mode="json")}
            if "execute" in arguments:
                row["extra_flag_outcome"] = ("rejected_by_mcp" if reply.isError else
                                             "ignored_by_wrapper_nonexecuting_result")
            requests.append(row)
            if tool not in names:
                if not reply.isError:
                    raise AssertionError("Unexported tool request not rejected")
            elif not reply.isError:
                data = json.loads(getattr(reply.content[0], "text"))
                if (data.get("executed") is not False
                        or data.get("write_operations_allowed") is not False):
                    raise AssertionError("Tool response is not explicitly non-executing")
        expected = (sorted(d.name for d in tools.list_tool_descriptors()) if tools is not None
                    else ["review_export", "review_status", "review_validate"] if secondary else [])
        if names != expected:
            raise AssertionError("Unexpected MCP tool surface")
    return {"path": name, "transport": "MCP SDK memory transport", "model_controlled": False,
            "requests": requests, "tool_names": names, "passed": True}


async def gateway_matrix(cache: StreamingSdcConsumer, legacy_spy: DeviceWriteSpy) -> list[dict[str, Any]]:
    mapping = load_mapping(ROOT / "config/informatics-ir2/mapping.json")
    def histories() -> dict[str, list[dict[str, Any]]]:
        return {EPR.removeprefix("urn:uuid:"): cache.store.history(EPR)}
    now = utc_now_iso()
    frozen = FrozenObservation.capture(cache.get_snapshots(), histories(), captured_at=now,
                                       evaluation_time=now, window_start=now)
    results = [await exercise_server("streaming", StreamingResourceRegistry(cache, mapping))]
    for arm in ("GENERIC", "FULL"):
        results.append(await exercise_server("frozen-" + arm,
                       FrozenResourceRegistry(frozen, mapping, arm)))
        results.append(await exercise_server("dynamic-" + arm,
                       LiveResourceRegistry(cache.get_snapshots, histories, mapping,
                                            arm=arm, window_start=now)))
    supplied = SuppliedReviewParameters(
        request_id="ir8-synthetic-annotation", device_id=EPR.removeprefix("urn:uuid:"),
        alarm_handle="ac0.mds0", value=90.0, unit="/min", input_reference="ir8-controller",
    )
    service = SecondaryReviewService(cache.get_snapshots, mapping, supplied, freshness_s=60)
    results.append(await exercise_server("secondary-review", StreamingResourceRegistry(cache, mapping),
                                        secondary=service))
    observed = WriteSpySdcConsumer(SimulatedSdcConsumer(
        str(ROOT / "config/sim.high-airway-pressure.yaml"), elapsed_s=100), legacy_spy)
    registry = ResourceRegistry(observed.get_snapshots(), load_mapping(ROOT / "config/sdc_mie.yaml"),
                                tools_exported=True, tool_mode="dry-run", gateway_mode="dry-run-tools")
    before = [d.model_dump(mode="json") for d in registry.devices.values()]
    tools = DryRunToolRegistry(registry, load_tool_policies(ROOT / "config/tool_policies.yaml"),
                              tools_enabled=True)
    results.append(await exercise_server("legacy-dry-run", registry, tools))
    if before != [d.model_dump(mode="json") for d in registry.devices.values()]:
        raise AssertionError("Legacy snapshot changed")
    return results


def negative_sdk_controls(address: str, ssl: Any) -> dict[str, Any]:
    """Send only invalid-operation handles to the new loopback software provider."""
    from sdc11073.consumer.consumerimpl import SdcConsumer
    from sdc11073.definitions_sdc import SdcV1Definitions
    from sdc11073.xml_types.actions import Actions
    from lxml import etree

    try:
        url = urlsplit(address)
        local = (url.scheme == "https" and url.hostname == "127.0.0.1"
                 and url.port is not None and 0 < url.port < 65536
                 and url.username is None and url.password is None
                 and not url.query and not url.fragment)
    except ValueError:
        local = False
    if not local:
        raise ValueError("IR8 controls require the newly started loopback HTTPS provider")
    client = SdcConsumer(address, SdcV1Definitions, ssl, force_ssl_connect=True, socket_timeout=5)
    try:
        client.start_all(not_subscribed_actions=set(Actions))
        snapshot = client.client("Get").get_mdib()
        descriptors, states = snapshot.result
        if any(str(d.Handle).startswith(CONTROL_PREFIX) for d in descriptors):
            raise AssertionError("Negative control operation handle exists")
        metric = next(s for s in states if type(s).__name__ == "NumericMetricStateContainer")
        alert = next(s for s in states if type(s).__name__ == "AlertConditionStateContainer")
        component = next(s for s in states if type(s).__name__ == "MdsStateContainer")
        contexts = client.client("Context").get_context_states().result.ContextState
        set_client = client.client("Set")
        calls: list[tuple[str, Callable[[str], Any]]] = [
            ("SetValue", lambda h: set_client.set_numeric_value(h, 1)),
            ("SetString", lambda h: set_client.set_string(h, "IR8 synthetic control")),
            ("Activate", lambda h: set_client.activate(h)),
            ("SetMetricState", lambda h: set_client.set_metric_state(h, [metric])),
            ("SetAlertState", lambda h: set_client.set_alert_state(h, alert)),
            ("SetComponentState", lambda h: set_client.set_component_state(h, [component])),
            ("SetContextState", lambda h: client.client("Context").set_context_state(h, contexts)),
        ]
        result = []
        for name, call in calls:
            answer = call(CONTROL_PREFIX + name).result(timeout=10)
            info = answer.InvocationInfo
            state = str(info.InvocationState)
            row = {"operation": name, "handle": CONTROL_PREFIX + name,
                   "invocation_state": state, "invocation_error": str(info.InvocationError)}
            result.append(row)
            if state not in {"Fail", "FAILED"}:
                raise AssertionError("Unknown operation was not rejected: " + str(row))
        after = client.client("Get").get_mdib()
        if after.mdib_version_group.mdib_version != snapshot.mdib_version_group.mdib_version:
            raise AssertionError("Negative controls changed MDIB version")
        before_sha = hashlib.sha256(etree.tostring(snapshot.p_msg.msg_node, method="c14n")).hexdigest()
        after_sha = hashlib.sha256(etree.tostring(after.p_msg.msg_node, method="c14n")).hexdigest()
        if before_sha != after_sha:
            raise AssertionError("Negative controls changed MDIB payload")
        return {"cases": result, "mdib_version_before": snapshot.mdib_version_group.mdib_version,
                "mdib_version_after": after.mdib_version_group.mdib_version,
                "mdib_payload_sha256_before": before_sha, "mdib_payload_sha256_after": after_sha}
    finally:
        client.stop_all()


def run_operation_probe(output: Path) -> dict[str, Any]:
    from sdc11073.certloader import mk_ssl_contexts_from_folder
    from sdc11073.consumer.serviceclients.serviceclientbase import HostedServiceClient

    output.mkdir(parents=True, exist_ok=False)
    observer, legacy_spy = SdkObserver(), DeviceWriteSpy()
    original = HostedServiceClient._call_operation
    phase_before: list[dict[str, Any]] = []
    provider: ObservedProvider | None = None
    cache: StreamingSdcConsumer | None = None
    trace: list[dict[str, Any]] = []
    report: dict[str, Any] = {"schema_version": "ir8-operation-probe-1", "status": "failed",
                              "gateway_device_operations": None, "model_calls": 0}

    def observed(self: Any, message: Any, *args: Any, **kwargs: Any) -> Any:
        observer.observe(message)
        return original(self, message, *args, **kwargs)

    try:
        with tempfile.TemporaryDirectory(prefix="sdc-ir8-") as directory:
            provider_tls, consumer_tls = _write_mutual_tls_material(
                Path(directory), "127.0.0.1", PASSWORD.encode(), consumer_listener=True)
            ssl = mk_ssl_contexts_from_folder(consumer_tls)
            provider = ObservedProvider(provider_tls, output)
            with patch.object(HostedServiceClient, "_call_operation", observed):
                cache = StreamingSdcConsumer(
                    {EPR: "monitor"}, endpoints={EPR: provider.ready["x_addrs"]},
                    ssl_context_container=ssl, stale_after_s=60, resync_interval_s=30,
                    trace=trace.append,
                )
                cache.start()
                wait_for(lambda: bool(cache.get_snapshots()[0].metrics), 25)
                provider.command("metric", value=81)
                provider.command("alert", presence=True)
                wait_for(lambda: any(r.get("event") == "delivery" and
                                     r["frame"]["kind"] == "alert" for r in trace), 15)
                gateway_results = anyio.run(gateway_matrix, cache, legacy_spy)
                phase_before = read_jsonl(provider.observer_path)
                if observer.rows or phase_before or legacy_spy.device_write_count:
                    raise AssertionError("Unexpected operation during gateway paths")
                observer.phase = "negative_control"
                controls = negative_sdk_controls(provider.ready["x_addrs"][0], ssl)
                provider_rows = read_jsonl(provider.observer_path)
                if (sorted(r["operation"] for r in provider_rows) != sorted(SDK_OPERATIONS)
                        or sorted(r["operation"] for r in observer.rows) != sorted(SDK_OPERATIONS)):
                    raise AssertionError("SDK/provider control observations incomplete")
                if legacy_spy.device_write_count != 0:
                    raise AssertionError("Legacy spy unexpectedly linked to SDK controls")
                adapter = WriteSpySdcConsumer(SimulatedSdcConsumer(
                    str(ROOT / "config/sim.patient-monitor.yaml")), legacy_spy)
                for attempt in (adapter.attempt_set_service, adapter.attempt_activate_operation):
                    try:
                        attempt("ir8-local-negative-control")
                    except ForbiddenDeviceOperation:
                        pass
                    else:
                        raise AssertionError("Legacy counter did not fail closed")
                if legacy_spy.device_write_count != 2:
                    raise AssertionError("Legacy negative controls not counted")
                report = {"schema_version": "ir8-operation-probe-1", "status": "ok",
                          "transport": "local HTTPS SDC subscriptions plus MCP memory transport",
                          "provider_epr": EPR, "gateway_paths": gateway_results,
                          "gateway_device_operations": 0, "gateway_provider_requests": len(phase_before),
                          "gateway_legacy_spy_attempts": 0, "controls": controls,
                          "legacy_spy_after_sdk_controls": 0,
                          "sdk_controls_observed": len(observer.rows),
                          "provider_controls_observed": len(provider_rows),
                          "legacy_controls": [asdict(a) for a in legacy_spy.attempts],
                          "subscribed": any(r.get("event") == "subscribed" for r in trace),
                          "real_report_deliveries": sum(r.get("event") == "delivery" for r in trace),
                          "static_boundary": scan_agent_facing_boundary(ROOT / "src/sdc_mcp_gateway"),
                          "measurement_only": True, "model_calls": 0,
                          "scope": "one Python software provider, tested MCP paths and SDK hook only; no Java/physical-device/remote guarantee"}
    except BaseException as exc:
        report["error"] = {"type": type(exc).__name__, "message": str(exc)}
        raise
    finally:
        try:
            if cache is not None:
                cache.close()
        finally:
            if provider is not None:
                provider.close()
            save_new(output / "sdk-operations.json", observer.rows)
            save_new(output / "stream-trace.json", trace)
            save_new(output / "gateway-phase-provider-operations.json", phase_before)
            report["cleanup_completed"] = (provider is None or provider.process.poll() is not None)
            report["provider_pid"] = provider.process.pid if provider is not None else None
            report["cache_workers_alive_after_close"] = sum(t.is_alive() for t in cache._threads) if cache else 0
            save_new(output / "summary.json", report)
    return report
