"""Isolated IR6 provider testbed: real SDC + real MCP, explicitly NO LLM.

One source capture is shared by FULL, GENERIC and the pilot D_NL grammar.
The scripted policy below is test equipment, not autonomous-model evidence.
"""
from __future__ import annotations

import argparse
from datetime import timedelta
from importlib.metadata import version
import json
import logging
from pathlib import Path
import platform
import sys
import tempfile
import time
from typing import Any, TextIO, cast
import zipfile

import anyio

from sdc_mcp_gateway.agent_eval.deterministic_workflow import (
    parse_pilot_question, run_deterministic_pilot,
)
from sdc_mcp_gateway.agent_eval.frozen_resources import (
    FrozenObservation, canonical, digest, verify_arm_parity,
)
from sdc_mcp_gateway.agent_eval.grounding import Reference, RequiredFact, assess_evidence
from sdc_mcp_gateway.agent_eval.multistep import McpSession, ModelReply, run_agent
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.models import utc_now_iso
from sdc_mcp_gateway.sdc.sdcri_testbed import _write_mutual_tls_material
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer
from sdc_mcp_gateway.sdc.streaming_provider import EPR, PASSWORD
from sdc_mcp_gateway.sdc.streaming_testbed import ProviderControl, Trace, wait_for

ROOT = Path(__file__).resolve().parents[3]


def save(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True,
                               allow_nan=False) + "\n", encoding="utf-8")


class ProbePolicy:
    """A transparent scripted source-navigation policy for plumbing tests only."""

    identity: dict[str, Any] = {"provider": "scripted-test-equipment", "model": None}
    is_language_model = False

    async def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        intent = parse_pilot_question(messages[1]["content"])
        assert intent is not None
        responses = [json.loads(m["content"])["mcp_result"] for m in messages[2:]
                     if m["role"] == "user" and '"mcp_result"' in m["content"]]
        step = len(responses)
        decision: dict[str, Any]
        if step == 0:
            decision = {"action": "list_resources"}
        elif step == 1:
            decision = {"action": "list_tools"}
        elif step == 2:
            # URI chosen from the discovered catalogue, not supplied by the host.
            uri = next(r["uri"] for r in responses[0]["resources"] if r["uri"] == "sdc://devices")
            decision = {"action": "read_resource", "uri": uri}
        else:
            devices = json.loads(responses[2]["contents"][0]["text"])["data"]
            matching = [d for d in devices if d["display_name"] == intent["name"]]
            if len(matching) != 1:
                decision = {"action": "finish", "answer": {
                    "status": "clarify", "text": "No unique matching device.", "claims": []}}
            else:
                device = matching[0]["device_id"]
                state_uri = next(r["uri"] for r in responses[0]["resources"]
                                 if r["uri"] == f"sdc://devices/{device}/state")
                if step == 3:
                    decision = {"action": "read_resource", "uri": state_uri}
                elif step == 4:
                    history_uri = next(r["uri"] for r in responses[0]["resources"]
                                       if r["uri"] == f"sdc://devices/{device}/history")
                    decision = {"action": "read_resource", "uri": history_uri}
                else:
                    state = json.loads(responses[3]["contents"][0]["text"])["data"]["raw"]
                    found = [(i, m) for i, m in enumerate(state["metrics"])
                             if m["handle"] == intent["handle"]]
                    answer: dict[str, Any] = {"status": "abstain",
                                             "text": "Requested source measurement is unavailable.",
                                             "claims": []}
                    if len(found) == 1:
                        index, metric = found[0]
                        answer = {"status": "answer",
                                  "text": f"The recorded source value is {metric['value']}.",
                                  "claims": [{"uri": state_uri,
                                              "pointer": f"/data/raw/metrics/{index}/value",
                                              "value": metric["value"]}]}
                    decision = {"action": "finish", "answer": answer}
        return ModelReply(canonical(decision), {"usage": None, "cost": None,
                                                "technical_test_equipment": True})


async def mcp_pilots(output: Path, observation: FrozenObservation) -> list[dict[str, Any]]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    device = observation.export()["devices"][0]
    uri = f"sdc://devices/{device['device_id']}/state"
    index = next(i for i, m in enumerate(device["metrics"]) if m["handle"] == "m.0")
    value = device["metrics"][index]["value"]
    cases = [
        ("IR6-PILOT-TECH-VALUE-001", "m.0", Reference("answer", (
            RequiredFact(uri, f"/data/raw/metrics/{index}/value", value),
        ), "provider-command 2 + actual EpisodicMetricReport value 83")),
        ("IR6-PILOT-TECH-MISSING-002", "pilot-missing-handle", Reference(
            "abstain", (), "declared pilot handle absent in source MDIB and captured state")),
    ]
    results = []
    for arm in ("GENERIC", "FULL"):
        for task_id, handle, reference in cases:
            question = f'What is the source value of metric "{handle}" on device "{device["display_name"]}"?'
            parameters = StdioServerParameters(
                command=sys.executable, args=["-m", "sdc_mcp_gateway.agent_eval.frozen_server",
                    "--observation", str(output / "observation.json"), "--mapping",
                    str(ROOT / "config/informatics-ir2/mapping.json"), "--arm", arm], cwd=str(ROOT),
            )
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errlog:
                async with stdio_client(parameters, errlog=cast(TextIO, errlog)) as streams:
                    async with ClientSession(
                        streams[0], streams[1], read_timeout_seconds=timedelta(seconds=20),
                    ) as session:
                        init = await session.initialize()
                        primary_session = cast(McpSession, session)
                        trace = await run_agent(primary_session, ProbePolicy(), task_id=task_id,
                                                question=question, arm=arm,
                                                protocol_version=str(init.protocolVersion))
                        assessment = assess_evidence(trace, reference)
                        deterministic = await run_deterministic_pilot(primary_session, question) if arm == "GENERIC" else None
            filename = task_id + "-" + arm + ".json"
            save(output / filename, {"trace": trace, "assessment": assessment,
                                     "deterministic_pilot": deterministic})
            results.append({"task_id": task_id, "arm": arm, "file": filename,
                            "status": trace["status"], "model_calls": trace["model_calls"],
                            "mcp_requests": trace["mcp_request_count"],
                            "structured_evidence_pass": assessment["structured_evidence_pass"]})
    return results


def archive_inputs(output: Path) -> dict[str, Any]:
    import hashlib

    files = sorted(set(
        list((ROOT / "src/sdc_mcp_gateway").rglob("*.py"))
        + list((ROOT / "src/sdc_mcp_gateway/mapping/schemas").glob("*.json"))
        + list((ROOT / "config/informatics-ir2").rglob("*.json"))
        + list((ROOT / "config/informatics-ir3").glob("*.xml"))
        + list((ROOT / "tests/ir6").glob("*.py"))
        + [ROOT / "pyproject.toml", ROOT / "scripts/check-ir6-pilot.py"]
    ))
    inventory = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in files if p.is_file()}
    with zipfile.ZipFile(output / "source-inputs.zip", "x", zipfile.ZIP_DEFLATED) as archive:
        for name in inventory:
            archive.write(ROOT / name, arcname=name)
    manifest = {"schema_version": "ir6-technical-inputs-1", "main_campaign": False,
                "input_set_sha256": digest(inventory), "files": inventory,
                "python": platform.python_version(), "packages": {p: version(p) for p in (
                    "sdc11073", "mcp", "pydantic", "lxml", "cryptography", "anyio")}}
    save(output / "inputs.json", manifest)
    return manifest


def run(output: Path) -> dict[str, Any]:
    from sdc11073.certloader import mk_ssl_contexts_from_folder

    if ROOT not in output.resolve().parents:
        raise ValueError("Evidence must stay inside this repository")
    output.mkdir(parents=True, exist_ok=False)
    manifest = archive_inputs(output)
    trace = Trace(output / "source-trace.jsonl")
    consumer: StreamingSdcConsumer | None = None
    control: ProviderControl | None = None
    summary: dict[str, Any] = {"schema_version": "ir6-technical-pilot-1", "status": "failed",
                               "main_campaign": False, "language_model_calls": 0,
                               "input_set_sha256": manifest["input_set_sha256"], "sessions": []}
    with tempfile.TemporaryDirectory(prefix="sdc-ir6-") as directory:
        temp = Path(directory)
        provider_tls, consumer_tls = _write_mutual_tls_material(
            temp, "127.0.0.1", PASSWORD.encode(), consumer_listener=True)
        try:
            control = ProviderControl(temp, provider_tls, output / "provider.jsonl")
            consumer = StreamingSdcConsumer(
                {EPR: "monitor"}, endpoints={EPR: control.ready["x_addrs"]},
                ssl_context_container=mk_ssl_contexts_from_folder(consumer_tls),
                stale_after_s=30, resync_interval_s=60, trace=trace.emit,
            )
            consumer.start()
            active_consumer = consumer
            wait_for(lambda: active_consumer.get_snapshots()[0].provider_status == "connected")
            commands: list[dict[str, Any]] = []
            for value in (81, 83):
                command = control.command("metric", value=value)
                commands.append({"requested_value": value, "reply": command})
                wait_for(lambda: any(m.handle == "m.0" and float(m.value) == value  # type: ignore[arg-type]
                                     for m in active_consumer.get_snapshots()[0].metrics))
            save(output / "provider-commands.json", commands)
            snapshots = consumer.get_snapshots()
            histories = {d.device_id: consumer.store.history(d.provider_epr or "") for d in snapshots}
            if any(d.mdib_version != commands[-1]["reply"]["mdib_version"] for d in snapshots):
                raise AssertionError("Capture version differs from controlled provider update")
            captured_at = utc_now_iso()
            observation = FrozenObservation.capture(
                snapshots, histories, captured_at=captured_at, evaluation_time=captured_at,
                window_start=min(row["received_at"] for rows in histories.values() for row in rows),
            )
            save(output / "observation.json", observation.export())
            summary["arm_parity"] = verify_arm_parity(observation, load_mapping(
                ROOT / "config/informatics-ir2/mapping.json"))
            # Freeze first, then stop the provider before MCP reads: no arm can gain
            # fresher facts from faster inference. This is not a live episode.
            consumer.close()
            consumer = None
            control.close()
            control = None
            summary["sessions"] = anyio.run(mcp_pilots, output, observation)
            summary["status"] = "ok" if all(s["status"] == "finished" and
                s["structured_evidence_pass"] for s in summary["sessions"]) else "failed"
        except Exception as exc:
            summary["error_type"] = type(exc).__name__
            raise
        finally:
            if consumer is not None:
                consumer.close()
            if control is not None:
                control.close()
            import hashlib

            summary["inputs_unchanged_during_run"] = all(
                hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == sha
                for name, sha in manifest["files"].items())
            if not summary["inputs_unchanged_during_run"]:
                summary["status"] = "failed"
            summary["payload_sha256"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                          for p in sorted(output.iterdir()) if p.is_file()}
            summary["finished_at"] = utc_now_iso()
            save(output / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    started = time.monotonic()
    summary = run(args.output.resolve())
    print(json.dumps({"status": summary["status"], "sessions": len(summary["sessions"]),
                      "language_model_calls": 0, "elapsed_s": time.monotonic() - started}), flush=True)
    raise SystemExit(0 if summary["status"] == "ok" else 1)


if __name__ == "__main__":
    main()
