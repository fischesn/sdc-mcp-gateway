from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import statistics
import time
from typing import Any

from sdc_mcp_gateway.revision.review_fixture import PROVIDER, ReviewFixture
from sdc_mcp_gateway.safety.authorization import AuthorizationContext
from sdc_mcp_gateway.sdc.state_store import iso

AUTH = AuthorizationContext(identity="synthetic-reviewer", reference="ir4-automated-test-only")
ROOT = Path(__file__).resolve().parents[3]


def mutate(f: ReviewFixture, scenario: str, threshold: float) -> None:
    if scenario == "unchanged":
        f.clock.tick(.25)
        f.sync()
    elif scenario in {"relevant_metric", "unrelated_metric"}:
        f.update("m0" if scenario == "relevant_metric" else "m1", value=73)
    elif scenario == "context":
        f.update("p0", association="Dis")
    elif scenario == "alarm_inactive":
        f.update("a0", presence=False)
    elif scenario in {"alarm_source", "unknown_alarm_source", "no_alarm_source"}:
        f.update("a0", source_metric_handles={"alarm_source": ["m1"],
                 "unknown_alarm_source": ["absent"], "no_alarm_source": []}[scenario])
    elif scenario == "provider_epoch":
        f.generation = f.store.begin_session(PROVIDER)
        f.sequence, f.mdib_version = "epoch-two", 0
        f.sync()
    elif scenario == "profile":
        f.store.profiles[PROVIDER] = "different-declared-profile"
    elif scenario == "device_reference":
        snapshots = f.store.snapshots()
        snapshots[0].device_id = "different-device"
        f.workflow._snapshots = lambda: snapshots
    elif scenario == "mapping_same_version":
        changed = f.mapping.model_copy(update={"description": "changed content, same version"})
        f.workflow.configure(changed, f.policy)
    elif scenario == "policy_same_version":
        changed_policy = f.policy.model_copy(update={"require_active": False})
        f.workflow.configure(f.mapping, changed_policy)
    elif scenario in {"invalid_quality", "unrelated_quality"}:
        f.update("m0" if scenario == "invalid_quality" else "m1", validity="Inv")
    elif scenario in {"unknown_time", "future_time", "unrelated_old_source"}:
        key = "m1" if scenario == "unrelated_old_source" else "m0"
        source = (None if scenario == "unknown_time" else f.clock.wall + 60
                  if scenario == "future_time" else f.clock.wall - threshold - .1)
        old = f.entities[key]
        f.entities[key] = replace(old, state_version=old.state_version + 1, source_time=source,
                                  content=old.content | {"timestamp": iso(source) if source is not None
                                                        else "unknown"})
        f.mdib_version += 1
        f.sync()
    elif scenario in {"incomplete", "disconnect"}:
        f.store.invalidate(PROVIDER, "controlled_test", disconnected=scenario == "disconnect")
    elif scenario == "expiry":
        f.clock.tick(2)
    elif scenario in {"deny_stale", "liveness_expiry"}:
        f.clock.tick(threshold + .1)
    elif scenario == "unmapped":
        f.update("m0", code="unknown-test-code")
    elif scenario == "same_version_conflict":
        old = f.entities["m0"]
        f.mdib_version += 1
        f.store.apply(f.frame([replace(old, content=old.content | {"value": 999})], "metric"))
    elif scenario == "descriptor_mismatch":
        old = f.entities["m0"]
        f.mdib_version += 1
        f.store.apply(f.frame([replace(old, descriptor_version=1, state_version=1)], "metric"))
    elif scenario == "missing_alarm":
        del f.entities["a0"]
        f.mdib_version += 1
        f.sync()
    elif scenario == "other_device":
        other = f.store.snapshots()[0].model_copy(deep=True)
        other.device_id = "other-provider"
        other.metrics[0].value = 999
        f.workflow._snapshots = lambda: f.store.snapshots() + [other]
    elif scenario not in {"deny", "missing_authorization", "duplicate_approval", "invalid_action"}:
        raise ValueError(scenario)


def run(output: Path) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=False)
    spec = json.loads((ROOT / "config/informatics-ir4/cases.json").read_text("utf-8"))
    rows = []
    for threshold in spec["thresholds_s"]:
        for scope in spec["scopes"]:
            for scenario in ([{"id": "age", "age_s": age} for age in spec["age_grid_s"]]
                             + spec["scenarios"]):
                f = ReviewFixture(threshold, scope)
                started = time.perf_counter_ns()
                proposed = f.workflow.propose("test-record", f.request, proposer="explicit-test-fixture",
                                             ttl_s=1 if scenario["id"] == "expiry" else 120)
                open_ns = time.perf_counter_ns() - started
                before = f.store.snapshots()[0].model_dump(mode="json")
                if scenario["id"] == "age":
                    f.clock.tick(scenario["age_s"])
                    f.sync()  # successful full read must not refresh old entity arrivals
                    expected = {"state": "approved", "reason": "review_record_approved_no_execution"} \
                        if scenario["age_s"] <= threshold else {"state": "expired", "reason": "stale_dependency"}
                else:
                    mutate(f, scenario["id"], threshold)
                    expected = scenario[scope]
                decision_before = f.store.snapshots()[0].model_dump(mode="json")
                action = "deny" if scenario["id"] in {"deny", "deny_stale"} else \
                    "unsupported" if scenario["id"] == "invalid_action" else "approve"
                authorization = None if scenario["id"] == "missing_authorization" else AUTH
                started = time.perf_counter_ns()
                result = f.workflow.decide("test-record", action=action, authorization=authorization)
                if scenario["id"] == "duplicate_approval":
                    result = f.workflow.decide("test-record", action=action, authorization=authorization)
                decide_ns = time.perf_counter_ns() - started
                started = time.perf_counter_ns()
                exported = f.workflow.export("test-record")
                export_ns = time.perf_counter_ns() - started
                observed = {"state": result["proposal"]["state"], "reason": result["reason"]}
                rows.append({
                    "threshold_s": threshold, "scope": scope, "scenario": scenario["id"],
                    "age_s": scenario.get("age_s"), "layer": "controlled_clock_in_memory_state_store",
                    "expected": expected, "observed": observed, "passed": expected == observed,
                    "opened_state": proposed["state"], "request": f.request.model_dump(),
                    "before": before, "decision_input": decision_before,
                    "result": result, "export": exported,
                    "timing_ns": {"open": open_ns, "decide": decide_ns, "export": export_ns},
                })
    with (output / "cases.jsonl").open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
    sensitivity = []
    for threshold in spec["thresholds_s"]:
        for scope in spec["scopes"]:
            selected = [r for r in rows if r["threshold_s"] == threshold and r["scope"] == scope]
            ages = [r for r in selected if r["scenario"] == "age"]
            sensitivity.append({
                "threshold_s": threshold, "scope": scope, "cases": len(selected),
                "passed": sum(r["passed"] for r in selected),
                "age_approvals": sum(r["observed"]["state"] == "approved" for r in ages),
                "age_rejections": sum(r["observed"]["state"] != "approved" for r in ages),
                "reasons": {reason: sum(r["observed"]["reason"] == reason for r in selected)
                            for reason in sorted({r["observed"]["reason"] for r in selected})},
                "median_ms": {phase: statistics.median(r["timing_ns"][phase] for r in selected) / 1e6
                              for phase in ("open", "decide", "export")},
            })
    summary = {"schema_version": "ir4-controlled-matrix-1",
               "status": "ok" if all(r["passed"] for r in rows) else "failed",
               "cases": len(rows), "passed": sum(r["passed"] for r in rows),
               "cells": sensitivity, "main_campaign": False,
               "failed_cases": [{k: r[k] for k in ("scenario", "scope", "threshold_s", "expected", "observed")}
                                for r in rows if not r["passed"]],
               "scope": "Controlled-clock development cases, not clinical or live protocol observations"}
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    summary = run(args.output)
    print(json.dumps({k: v for k, v in summary.items() if k != "cells"}, indent=2))
    if summary["status"] != "ok":
        raise SystemExit(1)

