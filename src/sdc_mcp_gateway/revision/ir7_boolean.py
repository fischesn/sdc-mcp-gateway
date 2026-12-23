"""Prospective paired Boolean-control sources; no model client or old answers."""
from __future__ import annotations

from copy import deepcopy
import random
from typing import Any
import uuid

from sdc_mcp_gateway.revision.ir7_preparation import (
    BOOLEAN_CONDITIONS, boolean_prompt, digest, execution_plan,
)


SEED = 20261123
HANDLE = "ac0.mds0"


def source_plan(seed: int = SEED) -> dict[str, Any]:
    if type(seed) is not int:
        raise ValueError("Integer seed required")
    cases = []
    for pair in range(1, 6):
        for presence in (True, False):
            case = f"B{pair if presence else pair + 5:02d}"
            cases.append({"case": case, "pair": f"pair-{pair:02d}",
                "provider_epr": uuid.uuid5(uuid.NAMESPACE_URL, f"ir7-boolean:{seed}:{case}").urn,
                "device_name": "Control Monitor " + chr(64 + pair), "profile_id": "monitor",
                "initial_metric": 61 + 4 * pair, "spo2": 93 + pair, "respiratory_rate": 12 + pair,
                "alarm_handle": HANDLE, "initial_presence": not presence, "expected_presence": presence})
    random.Random(seed).shuffle(cases)
    return {"schema_version": "ir7-boolean-source-plan-1", "seed": seed, "cases": cases,
        "case_count": 10, "active_cases": 5, "inactive_cases": 5, "paired_templates": 5,
        "provider_starts_planned": 10, "one_fresh_provider_per_case": True,
        "explicit_single_transition_before_each_capture": True,
        "condition_differences": "only the neutral/true-example/false-example instruction suffix",
        "sources_selected_before_model_answers": True, "old_ir6_sources_or_responses_reused": False,
        "clinical_independence_claimed": False, "model_calls_authorized": False,
        "methods_frozen": False, "paid_start_authorized": False}


def model_context(state_payload: dict[str, Any], device_name: str) -> dict[str, Any]:
    """Only a generic frozen state and the observation question; no history/oracle."""
    data = state_payload["data"]
    if set(data) != {"raw", "evaluation_time", "window_start"}:
        raise ValueError("Only the generic frozen state belongs in this control")
    if data["raw"]["display_name"] != device_name or data["raw"]["provider_status"] != "connected":
        raise ValueError("Wrong or unavailable source")
    alarms = [a for a in data["raw"]["alarms"] if a["handle"] == HANDLE]
    if len(alarms) != 1 or type(alarms[0]["presence"]) is not bool:
        raise ValueError("A unique source Boolean is required")
    return {"question": f'At the declared evaluation time, is alarm "{HANDLE}" on device "{device_name}" active?',
            "state": deepcopy(state_payload)}


def slot_bindings(cases: list[dict[str, Any]]) -> dict[str, Any]:
    indexed = {c["case"]: c for c in cases}
    if len(indexed) != 10 or {k for k in indexed} != {f"B{i:02d}" for i in range(1, 11)}:
        raise ValueError("Exactly ten prospective cases required")
    queue = execution_plan()
    expected = {r["case"]: r["expected_active_alarm"] for r in queue["boolean_reference_cases_coordinator_only"]}
    if any(type(c["expected_presence"]) is not bool or c["expected_presence"] is not expected[name]
           for name, c in indexed.items()):
        raise ValueError("Source truth differs from the already planned Boolean slots")
    slots = [{**slot, "context": f"contexts/{slot['case']}.json", "reference_case": slot["case"],
              "context_sha256": indexed[slot["case"]]["context_sha256"],
              "instruction_sha256": digest(boolean_prompt(slot["condition"]))}
             for slot in queue["slots"] if slot["phase"] == "boolean"]
    return {"schema_version": "ir7-boolean-slot-bindings-1", "slots": slots,
            "slot_count": 90, "case_count": 10, "models_bound": False,
            "case_context_identical_across_models_and_instructions": True,
            "conditions": list(BOOLEAN_CONDITIONS), "model_calls": 0, "paid_start_authorized": False}
