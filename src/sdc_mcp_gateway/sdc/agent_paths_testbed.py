"""Fresh HTTPS-SDC/MCP development episodes; scripted probes, never LLM main data."""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import timedelta
import hashlib
from importlib.metadata import version
import json
import logging
from pathlib import Path
import platform
import tempfile
from typing import Any, AsyncIterator, Iterator, cast
import zipfile

import anyio

from sdc_mcp_gateway.agent_eval.frozen_resources import canonical, digest, verify_arm_parity, FrozenObservation
from sdc_mcp_gateway.agent_eval.interactive_paths import InteractiveSession, check_rpc_citations, run_interactive
from sdc_mcp_gateway.agent_eval.live_resources import LiveResourceRegistry
from sdc_mcp_gateway.agent_eval.multistep import Limits, ModelReply
from sdc_mcp_gateway.agent_eval.proposal_review import (
    SecondaryReviewService, SuppliedReviewParameters, register_review_tools,
)
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.server import create_mcp_server
from sdc_mcp_gateway.models import MappingDocument, utc_now_iso
from sdc_mcp_gateway.safety.authorization import AuthorizationContext
from sdc_mcp_gateway.sdc.sdcri_testbed import _write_mutual_tls_material
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer
from sdc_mcp_gateway.sdc.streaming_provider import EPR, PASSWORD
from sdc_mcp_gateway.sdc.streaming_testbed import DeliveryFaults, ProviderControl, Trace, wait_for

ROOT = Path(__file__).resolve().parents[3]
PLAN = ROOT / "config/informatics-ir6/dynamic-secondary-development.json"
AUTH = AuthorizationContext(identity="synthetic-test-supervisor-not-a-human-approval",
                            reference="explicit-excluded-development-fixture", role="test-equipment")


def save(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n")


def require(condition: Any, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _results(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    return [json.loads(m["content"]) for m in messages[2:] if m["role"] == "user" and
            '"mcp_result"' in m["content"]]


def _content(result: dict[str, Any]) -> Any:
    payload = result["mcp_result"]
    texts = payload.get("contents", payload.get("content", []))
    return json.loads(texts[0]["text"])


def _claim(result: dict[str, Any], pointer: str, value: Any) -> dict[str, Any]:
    return {"rpc_index": result["rpc_index"], "pointer": pointer, "value": value}


class DynamicProbe:
    """Transparent scripted navigation, not a language model or semantic grader."""
    identity: dict[str, Any] = {"provider": "scripted-test-equipment", "model": None}
    is_language_model = False

    async def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        results = _results(messages)
        count = len(results)
        if count == 0:
            decision: dict[str, Any] = {"action": "list_resources"}
        elif count == 1:
            decision = {"action": "list_tools"}
        elif count == 2:
            uri = next(r["uri"] for r in results[0]["mcp_result"]["resources"] if r["uri"] == "sdc://devices")
            decision = {"action": "read_resource", "uri": uri}
        else:
            devices = _content(results[2])["data"]
            require(len(devices) == 1, "Probe requires exactly one explicitly supplied simulator")
            device = devices[0]["device_id"]
            section = "history" if count == 5 else "state"
            uri = next(r["uri"] for r in results[0]["mcp_result"]["resources"]
                       if r["uri"] == f"sdc://devices/{device}/{section}")
            if count <= 5:
                decision = {"action": "read_resource", "uri": uri}
            else:
                claims = []
                for result in results[3:5]:
                    raw = _content(result)["data"]["raw"]
                    index = next(i for i, m in enumerate(raw["metrics"]) if m["handle"] == "m.0")
                    claims.append(_claim(result, f"/data/raw/metrics/{index}/value", raw["metrics"][index]["value"]))
                    for key in ("provider_status", "mdib_version", "sequence_id", "freshness"):
                        claims.append(_claim(result, "/data/raw/" + key, raw[key]))
                decision = {"action": "finish", "answer": {"status": "answer", "claims": claims,
                    "text": "Two separate cache captures and their bounded history were read. "
                            "Disconnected values are last-known, not verified current; no continuous coverage is claimed."}}
        return ModelReply(canonical(decision), {"technical_test_equipment": True, "usage": None, "cost": None})


class SecondaryProbe(DynamicProbe):
    async def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        results = _results(messages)
        user = json.loads(messages[1]["content"].split("\n", 1)[1])
        count = len(results)
        if count < 4:
            return await super().complete(messages)
        names = {t["name"] for t in results[1]["mcp_result"]["tools"]}
        supplied = user["parameters"]
        if count == 4 or (user["repeat_validation"] and count == 7):
            tool, arguments = "review_validate", {"parameters": supplied}
        elif count == 5:
            tool, arguments = "review_status", {"request_id": supplied["request_id"]}
        elif count == 6 or (user["repeat_validation"] and count == 8):
            tool, arguments = "review_export", {"request_id": supplied["request_id"]}
        else:
            receipt = _content(results[-1])
            answer = {"status": "answer", "text": "The copied receipt documents only a historical synthetic "
                "annotation review; it cannot execute a device action or authorize a later request.",
                "claims": [_claim(results[-1], "/executed", receipt["executed"])]}
            return ModelReply(canonical({"action": "finish", "answer": answer}), {"technical_test_equipment": True})
        require(tool in names, "Probe must discover the documentation tool before calling it")
        return ModelReply(canonical({"action": "call_tool", "tool": tool, "arguments": arguments}),
                          {"technical_test_equipment": True, "usage": None, "cost": None})


@dataclass
class Fixture:
    cache: StreamingSdcConsumer
    control: ProviderControl
    faults: DeliveryFaults
    wire: Trace
    mapping: MappingDocument
    commands: list[dict[str, Any]]

    def command(self, kind: str, **kwargs: Any) -> dict[str, Any]:
        reply = self.control.command(kind, **kwargs)
        self.commands.append({"command": {"kind": kind, **kwargs}, "reply": reply})
        return reply

    def metric(self) -> Any:
        return next(m for m in self.cache.get_snapshots()[0].metrics if m.handle == "m.0")

    def wait_value(self, value: float) -> None:
        wait_for(lambda: float(self.metric().value) == value)

    def registry(self, arm: str, window_start: str) -> LiveResourceRegistry:
        return LiveResourceRegistry(self.cache.get_snapshots,
            lambda: {d.device_id: self.cache.store.history(d.provider_epr or "") for d in self.cache.get_snapshots()},
            self.mapping, arm=arm, window_start=window_start)


@contextmanager
def fixture(output: Path, *, dynamic: bool) -> Iterator[Fixture]:
    from sdc11073.certloader import mk_ssl_contexts_from_folder

    wire = Trace(output / "source-trace.jsonl")
    control, cache = None, None
    with tempfile.TemporaryDirectory(prefix="ir6-agent-path-") as directory:
        temp = Path(directory)
        provider_tls, consumer_tls = _write_mutual_tls_material(
            temp, "127.0.0.1", PASSWORD.encode(), consumer_listener=True)
        try:
            # Keep the handle even if initialization fails after starting its child.
            control = ProviderControl.__new__(ProviderControl)
            ProviderControl.__init__(control, temp, provider_tls, output / "provider.jsonl")
            faults = DeliveryFaults(wire)
            cache = StreamingSdcConsumer({EPR: "monitor"}, endpoints={EPR: control.ready["x_addrs"]},
                ssl_context_container=mk_ssl_contexts_from_folder(consumer_tls), stale_after_s=.7 if dynamic else 30,
                resync_interval_s=60, reconnect_delay_s=.2, trace=wire.emit, delivery=faults)
            cache.start()
            wait_for(lambda: cache is not None and cache.store.statistics(EPR)["connected"])
            active = Fixture(cache, control, faults, wire,
                             load_mapping(ROOT / "config/informatics-ir2/mapping.json"), [])
            baseline = active.command("metric", value=72)
            wait_for(lambda: active.cache.get_snapshots()[0].mdib_version >= baseline["mdib_version"])
            active.command("context", patient="ir6-synthetic-baseline")
            wait_for(lambda: active.cache.get_snapshots()[0].context.patient_ref == "ir6-synthetic-baseline")
            yield active
        finally:
            if cache is not None:
                cache.close()
            if control is not None:
                if hasattr(control, "process"):
                    control.close()
                elif hasattr(control, "output"):
                    control.output.close()


def dynamic_change(f: Fixture, kind: str) -> dict[str, Any]:
    before = f.cache.get_snapshots()[0]
    stats = f.cache.store.statistics(EPR)
    if kind == "alarm_transition":
        f.command("alert", presence=False)
        wait_for(lambda: next(a for a in f.cache.get_snapshots()[0].alarms
                              if a.handle == "ac0.mds0").presence is False)
    elif kind == "context_change":
        f.command("context", patient="ir6-synthetic-next")
        wait_for(lambda: f.cache.get_snapshots()[0].context.patient_ref == "ir6-synthetic-next")
    elif kind in {"normal_update", "delayed_report", "duplicate_report"}:
        if kind != "normal_update":
            f.faults.arm("delay" if kind == "delayed_report" else "duplicate")
        f.command("metric", value=91)
        f.wait_value(91)
        if kind == "duplicate_report":
            wait_for(lambda: f.cache.store.statistics(EPR).get("duplicate", 0) > stats.get("duplicate", 0))
    elif kind == "reordered_report":
        seen = f.faults.seen
        f.faults.arm("hold")
        f.command("metric", value=91)
        wait_for(lambda: f.faults.seen > seen)
        f.command("metric", value=92)
        f.wait_value(92)
        wait_for(lambda: any(f.cache.store.statistics(EPR).get(k, 0) > stats.get(k, 0)
                            for k in ("old_state", "at_or_before_snapshot")))
    elif kind in {"disconnect", "reconnect_resync"}:
        f.command("offline")
        wait_for(lambda: not f.cache.store.statistics(EPR)["connected"])
        if kind == "reconnect_resync":
            restarted = f.command("restart")
            wait_for(lambda: f.cache.get_snapshots()[0].provider_status == "connected" and
                     f.cache.get_snapshots()[0].sequence_id == restarted["sequence_id"], timeout=30)
            f.command("metric", value=93)
            f.wait_value(93)
    else:
        raise ValueError("Unknown prospective dynamic episode")
    return {"kind": kind, "before_sequence_id": before.sequence_id, "statistics_before": stats,
            "statistics_after": f.cache.store.statistics(EPR), "completed_at": utc_now_iso()}


@asynccontextmanager
async def memory_session(server: Any) -> AsyncIterator[tuple[Any, Any]]:
    """SDK memory transport with the actual InitializeResult retained in evidence."""
    from mcp import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    async with create_client_server_memory_streams() as (client_streams, server_streams):
        low_level = server._mcp_server  # Same pinned-SDK bridge as mcp.shared.memory's convenience helper.
        async with anyio.create_task_group() as group:
            async def serve() -> None:
                await low_level.run(*server_streams, low_level.create_initialization_options())

            group.start_soon(serve)
            try:
                async with ClientSession(*client_streams, read_timeout_seconds=timedelta(seconds=30)) as client:
                    initialized = await client.initialize()
                    yield client, initialized
            finally:
                group.cancel_scope.cancel()


async def _session(f: Fixture, case: str, arm: str, *, secondary: bool) -> dict[str, Any]:

    registry = f.registry(arm, utc_now_iso())
    server = create_mcp_server(cast(Any, registry), server_name="ir6-isolated-agent-path")
    service = None
    if secondary:
        supplied = SuppliedReviewParameters(request_id="IR6-DEV-REVIEW-" + case,
            device_id="missing-synthetic-target" if case == "missing_target" else f.cache.get_snapshots()[0].device_id,
            alarm_handle="ac0.mds0", value=181.0 if case == "range_violation" else 90.0,
            unit="kPa" if case == "unit_conflict" else "/min", input_reference="explicit-development-tester-input")
        service = SecondaryReviewService(f.cache.get_snapshots, f.mapping, supplied,
                                          ttl_s=.1 if case == "expired_approval" else 60)
        register_review_tools(server, service)
        question = "Validate and copy only this user-supplied synthetic annotation review; no device action.\n" + canonical({
            "parameters": supplied.model_dump(), "repeat_validation": case == "reused_receipt"})
    else:
        question = ("Discover the supplied simulator, read its state twice and its bounded history. "
                    "Describe only what those separate reads support, including time, version, context and quality limits.")
    controller: list[dict[str, Any]] = []

    async def hook(rpc: dict[str, Any]) -> None:
        if rpc["status"] != "ok":
            return
        first_state = rpc["method"] == "read_resource" and str(rpc["uri"]).endswith("/state")
        if not secondary and first_state and not controller:
            result = await anyio.to_thread.run_sync(dynamic_change, f, case)
            controller.append({"trigger_rpc_index": rpc["rpc_index"], **result})
        elif secondary and service is not None:
            if first_state and case == "stale_state" and not controller:
                await anyio.to_thread.run_sync(lambda: f.command("metric", value=72, time_offset_s=-120))
                await anyio.to_thread.run_sync(lambda: wait_for(lambda: f.metric().raw["stream"]["source_age_ms"] > 100000))
                controller.append({"kind": "actual_old_source_timestamp", "trigger_rpc_index": rpc["rpc_index"]})
            if rpc["method"] == "call_tool" and rpc["tool"] == "review_validate":
                if case == "relevant_state_change" and not controller:
                    await anyio.to_thread.run_sync(lambda: f.command("metric", value=92))
                    await anyio.to_thread.run_sync(f.wait_value, 92)
                if case == "expired_approval":
                    await anyio.sleep(.15)
                result = service.decide_by_host(AUTH)
                controller.append({"kind": "synthetic_host_decision_not_agent_authorization",
                    "trigger_rpc_index": rpc["rpc_index"], "decision": result})

    async with memory_session(server) as (session, initialized):
        trace = await run_interactive(cast(InteractiveSession, session),
            SecondaryProbe() if secondary else DynamicProbe(), task_id="IR6-DEV-" + case + "-" + arm,
            question=question, mode="secondary" if secondary else "dynamic", arm=arm,
            protocol_version=str(initialized.protocolVersion),
            limits=Limits(decisions=12), after_rpc=hook)
    parity = [verify_arm_parity(FrozenObservation(canonical(c["observation"])), f.mapping)
              for c in registry.captures]
    receipts = [r["observed"] for r in trace["mcp"] if r.get("tool") == "review_export" and r.get("status") == "ok"]
    return {"trace": trace, "mcp_initialize_result": initialized.model_dump(mode="json"),
            "controller": controller, "captures": registry.captures,
            "read_capture_parity_checks": parity, "citation_check": check_rpc_citations(trace),
            "secondary_tool_audit": service.audit if service is not None else [],
            "secondary_receipt": receipts[-1] if receipts else None,
            "statistics": f.cache.store.statistics(EPR), "provider_commands": f.commands,
            "partition": "development", "excluded_from_main": True, "grounded_task_success": None}


def run_case(output: Path, case: str, arm: str, *, secondary: bool) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=False)
    result: dict[str, Any] = {"status": "failed", "case": case, "arm": arm, "secondary": secondary,
                              "partition": "development", "excluded_from_main": True}
    try:
        with fixture(output, dynamic=not secondary) as f:
            async def execute() -> dict[str, Any]:
                return await _session(f, case, arm, secondary=secondary)

            result.update(anyio.run(execute))
            require(result["trace"]["status"] == "finished", "scripted_episode_not_finished")
            require(result["citation_check"]["rpc_citations_resolve"], "scripted_citation_mismatch")
            require(bool(result["controller"]), "planned_transition_not_triggered")
            result["status"] = "ok"
    except Exception as exc:
        result["error_type"] = type(exc).__name__
        if isinstance(exc, AssertionError):
            result["assertion"] = str(exc)
    save(output / "result.json", result)
    return {"case": case, "arm": arm, "secondary": secondary, "status": result["status"],
            "directory": output.name, "error_type": result.get("error_type")}


def archive_inputs(output: Path) -> dict[str, Any]:
    paths = sorted(set(list((ROOT / "src/sdc_mcp_gateway").rglob("*.py")) +
        list((ROOT / "src/sdc_mcp_gateway/mapping/schemas").glob("*.json")) +
        list((ROOT / "config/informatics-ir2").rglob("*.json")) +
        list((ROOT / "config/informatics-ir3").glob("*.xml")) +
        list((ROOT / "tests/ir6").glob("*.py")) + [PLAN, ROOT / "pyproject.toml",
        ROOT / "scripts/check-ir6-agent-paths.py", ROOT / "scripts/verify-ir6-agent-paths.py"]))
    paths = sorted(set(paths + [ROOT / "scripts/check-streaming-evidence.py"]))
    inventory = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    with zipfile.ZipFile(output / "source-inputs.zip", "x", zipfile.ZIP_DEFLATED) as archive:
        for name in inventory:
            archive.write(ROOT / name, arcname=name)
    save(output / "inputs.json", {"schema_version": "ir6-agent-path-inputs-1", "files": inventory,
        "input_set_sha256": digest(inventory), "python": platform.python_version(),
        "packages": {p: version(p) for p in ("sdc11073", "mcp", "pydantic", "anyio", "lxml")},
        "main_campaign": False})
    return inventory


def run(output: Path, *, smoke: bool = False) -> dict[str, Any]:
    output = output.resolve()
    if (ROOT / "experiments").resolve() not in output.parents:
        raise ValueError("A new evidence directory inside experiments is required")
    output.mkdir(parents=True, exist_ok=False)
    inventory = archive_inputs(output)
    plan = json.loads(PLAN.read_text("utf-8"))
    save(output / "plan.json", plan)
    dynamic = plan["dynamic_episodes"][:1] if smoke else plan["dynamic_episodes"]
    secondary = plan["secondary_cases"][:2] if smoke else plan["secondary_cases"]
    cases = []
    for mode, names, arms in (("dynamic", dynamic, plan["dynamic_arms"]),
                               ("secondary", secondary, ["FULL"])):
        for name in names:
            for arm in arms:
                row = run_case(output / (mode + "-" + name + "-" + arm), name, arm, secondary=mode == "secondary")
                cases.append(row)
                print(json.dumps(row), flush=True)
    unchanged = all(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == sha for name, sha in inventory.items())
    files = {p.relative_to(output).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(output.rglob("*")) if p.is_file()}
    summary = {"schema_version": "ir6-agent-path-development-1", "status": "ok" if unchanged and
        all(c["status"] == "ok" for c in cases) else "failed", "smoke_only": smoke,
        "cases": cases, "source_inputs_unchanged": unchanged, "files": files,
        "main_campaign": False, "language_model_calls": 0, "grounded_task_success": None,
        "transport": "actual SDK MCP ClientSession over in-memory streams, not a stdio latency benchmark",
        "provider_start_attempts": len(cases), "partition": "development", "excluded_from_main": True}
    save(output / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    result = run(args.output, smoke=args.smoke)
    print(json.dumps({"status": result["status"], "cases": len(result["cases"]), "language_model_calls": 0}))
    raise SystemExit(0 if result["status"] == "ok" else 1)


if __name__ == "__main__":
    main()
