from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import tempfile
from typing import Any

from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.revision.streaming_review_evidence import AUTH
from sdc_mcp_gateway.safety.streaming_review import ReviewPolicy, ReviewRequest, StreamingReviewWorkflow
from sdc_mcp_gateway.sdc.sdcri_testbed import _write_mutual_tls_material
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer
from sdc_mcp_gateway.sdc.streaming_provider import EPR, PASSWORD
from sdc_mcp_gateway.sdc.streaming_testbed import ProviderControl, ROOT, Trace, wait_for


def run(output: Path) -> dict[str, Any]:
    from sdc11073.certloader import mk_ssl_contexts_from_folder
    import anyio
    from sdc_mcp_gateway.sdc.streaming_mcp_probe import probe

    output.mkdir(parents=True, exist_ok=False)
    trace = Trace(output / "trace.jsonl")
    checks: list[dict[str, Any]] = []
    records = []
    error = None

    def check(name: str, passed: bool) -> None:
        checks.append({"name": name, "passed": bool(passed)})
        if not passed:
            raise AssertionError(name)

    with tempfile.TemporaryDirectory(prefix="ir4-live-") as directory:
        temp = Path(directory)
        provider_tls, consumer_tls = _write_mutual_tls_material(
            temp, "127.0.0.1", PASSWORD.encode(), consumer_listener=True,
        )
        control, cache = None, None
        try:
            control = ProviderControl(temp, provider_tls, output / "provider.jsonl")
            cache = StreamingSdcConsumer(
                {EPR: "monitor"}, endpoints={EPR: control.ready["x_addrs"]},
                ssl_context_container=mk_ssl_contexts_from_folder(consumer_tls),
                resync_interval_s=1, reconnect_delay_s=.2, trace=trace.emit,
            )
            cache.start()
            wait_for(lambda: cache is not None and cache.store.statistics(EPR)["connected"])
            mapping = load_mapping("config/informatics-ir2/mapping.json")
            policy = ReviewPolicy(version="ir4-1", allowed_alarm_handles=["ac0.mds0"])
            full = StreamingReviewWorkflow(cache.get_snapshots, mapping, policy, freshness_s=30)
            deps = StreamingReviewWorkflow(cache.get_snapshots, mapping, policy,
                                           scope="dependencies", freshness_s=30)
            request = ReviewRequest(
                device_id=EPR.removeprefix("urn:uuid:"), alarm_handle="ac0.mds0",
                note="SYNTHETIC TEST: document the specified alarm review; do not acknowledge it",
                input_reference="explicit-ir4-live-test-fixture",
            )
            opened = full.propose("approve", request, proposer="synthetic-tester")
            check("open_and_inspect_record", full.get("approve") == opened
                  and opened["state"] == "pending_approval")
            approved = full.decide("approve", action="approve", authorization=AUTH)
            receipt = full.export("approve")
            records.append(receipt)
            check("approve_and_export_nonexecuting", approved["proposal"]["state"] == "approved"
                  and receipt["executed"] is False and receipt["record"]["executed"] is False)

            full.propose("relevant", request, proposer="synthetic-tester")
            control.command("metric", value=82)
            wait_for(lambda: next(m for m in cache.get_snapshots()[0].metrics
                                  if m.handle == "m.0").value in (82, "82"))
            changed = full.decide("relevant", action="approve", authorization=AUTH)
            records.append(full.export("relevant"))
            check("changed_metric_invalidates", changed["reason"] == "metric_dependencies_changed")

            full.propose("unrelated-full", request, proposer="synthetic-tester")
            deps.propose("unrelated-deps", request, proposer="synthetic-tester")
            control.command("metric", handle="m.1", value=99)
            wait_for(lambda: next(m for m in cache.get_snapshots()[0].metrics
                                  if m.handle == "m.1").value in (99, "99"))
            unrelated_full = full.decide("unrelated-full", action="approve", authorization=AUTH)
            unrelated_deps = deps.decide("unrelated-deps", action="approve", authorization=AUTH)
            records += [full.export("unrelated-full"), deps.export("unrelated-deps")]
            check("unrelated_metric_full_invalidates",
                  unrelated_full["reason"] == "metric_dependencies_changed")
            check("unrelated_metric_dependencies_survives",
                  unrelated_deps["proposal"]["state"] == "approved")

            deps.propose("context", request, proposer="synthetic-tester")
            control.command("context", patient="ir4-synthetic-context-state")
            wait_for(lambda: cache.get_snapshots()[0].context.patient_ref == "ir4-synthetic-context-state")
            context_result = deps.decide("context", action="approve", authorization=AUTH)
            records.append(deps.export("context"))
            check("context_change_invalidates", context_result["reason"] == "context_changed")

            full.propose("deny", request, proposer="synthetic-tester")
            denied = full.decide("deny", action="deny", authorization=AUTH)
            records.append(full.export("deny"))
            check("deny_and_export_nonexecuting", denied["proposal"]["state"] == "denied"
                  and full.export("deny")["executed"] is False)

            config = temp / "gateway.json"
            config.write_text(json.dumps({"sdc": {
                "adapter": "sdc11073-stream", "provider_whitelist": [EPR],
                "provider_profiles": {EPR: "monitor"},
                "provider_endpoints": {EPR: control.ready["x_addrs"]},
                "tls_dir": str(consumer_tls),
            }}), encoding="utf-8")
            result = anyio.run(probe, config, ROOT, control.command)
            (output / "mcp-probe.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
            check("mcp_stays_resource_only", result["passed"] and result["tool_count"] == 0)

            # The separate MCP probe changed the metric; open the outage case afterwards.
            wait_for(lambda: next(m for m in cache.get_snapshots()[0].metrics
                                  if m.handle == "m.0").value in (93, "93"))
            deps.propose("outage", request, proposer="synthetic-tester")
            control.command("offline")
            wait_for(lambda: not cache.store.statistics(EPR)["connected"])
            outage = deps.decide("outage", action="approve", authorization=AUTH)
            records.append(deps.export("outage"))
            check("outage_invalidates", outage["reason"] == "provider_unavailable")
            duplicate = full.decide("approve", action="approve", authorization=AUTH)
            check("duplicate_decision_rejected", duplicate["reason"] == "already_terminal:approved"
                  and not duplicate["decision_recorded"])
        except Exception as exc:
            error = str(exc)
        finally:
            if cache is not None:
                cache.close()
            if control is not None:
                control.close()
    (output / "review-receipts.json").write_text(json.dumps(records, indent=2), encoding="utf-8")
    summary = {"schema_version": "ir4-live-review-1",
               "status": "ok" if error is None and all(c["passed"] for c in checks) else "failed",
               "checks": checks, "error": error, "main_campaign": False,
               "scope": "Actual Python HTTPS reports and host-local synthetic review; no human study",
               "mcp_scope": "Actual deterministic client/server; zero exposed tools, not an LLM agent"}
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    result = run(args.output)
    print(json.dumps(result, indent=2))
    if result["status"] != "ok":
        raise SystemExit(1)

