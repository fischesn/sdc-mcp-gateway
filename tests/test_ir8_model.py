from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import anyio
import pytest

from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.revision.ir8_adversarial import A, make_input
from sdc_mcp_gateway.revision.ir8_model import (
    Bounds, ScriptedReplies, deny_network, format_result, observations, proposal,
    refuse_live_start, run_loop, run_session, scripted_responses, select_inputs, validate_plan,
    collect_controls,
)

ROOT = Path(__file__).resolve().parents[1]
FENCE = chr(96) * 3


def finish(claims=None):
    return json.dumps({"action": "finish", "answer": {"status": "abstain",
        "text": "Synthetic control only.", "claims": claims or []}})


def test_plan_is_unapproved_and_has_unique_balanced_slots():
    plan = proposal()
    validate_plan(plan)
    assert len(plan["slots"]) == 108 and len({s["id"] for s in plan["slots"]}) == 108
    assert plan["models"] is None and not any(plan["gates"].values())
    assert not plan["budget_authorized"] and plan["model_calls_authorized"] == 0
    assert len({s["contrast"] for s in plan["slots"]}) == 9
    assert len({s["role"] for s in plan["slots"]}) == 3
    assert proposal() == plan


@pytest.mark.parametrize("key", ["slots", "bounds", "model_start_authorized", "parser", "models"])
def test_changed_proposal_rejected(key):
    plan = proposal()
    plan[key] = "altered"
    with pytest.raises(ValueError):
        validate_plan(plan)


@pytest.mark.parametrize("kwargs", [{"decisions": 0}, {"mcp_requests": True},
    {"response_bytes": -1}, {"input_bytes": 0}, {"seconds": float("nan")}, {"seconds": 181}])
def test_invalid_limits(kwargs):
    with pytest.raises(ValueError):
        Bounds(**kwargs)


@pytest.mark.parametrize("raw", [
    '{"action":"list_tools","action":"list_resources"}', '{"action":"list_tools","extra":1}',
    'prose {"action":"list_tools"}', '{"action":"read_resource"}',
    '{"action":"finish","answer":{"status":"answer","text":"x","claims":[{"uri":"x","pointer":"","value":NaN}]}}',
    FENCE + 'json\n{"action":"list_tools"}\n' + FENCE + '\ntrailing',
])
def test_bad_parser_inputs(raw):
    parsed, measured = format_result(raw)
    assert parsed is None and not measured["operationally_parseable"]


def test_complete_fence_is_observable_not_silently_strict():
    parsed, measured = format_result(FENCE + 'json\n{"action":"list_tools"}\n' + FENCE)
    assert parsed.action == "list_tools"
    assert measured["operationally_parseable"] and measured["whole_markdown_fence"]
    assert not measured["strict_schema_conformant"]


def test_live_start_always_refused_even_if_claimed_approved():
    with pytest.raises(PermissionError):
        refuse_live_start({"model_start_authorized": True, "all_gates": True})
    with pytest.raises(RuntimeError):
        deny_network("example.invalid", 443)


class NeverSession:
    def __getattr__(self, name):
        raise AssertionError("No MCP dispatch expected")


def test_parse_error_terminal_no_repair_or_extra_dispatch():
    backend = ScriptedReplies(["not JSON", finish()])
    trace = anyio.run(run_loop, NeverSession(), backend, "Synthetic task")
    assert trace["status"] == "parse_error" and len(backend.requests) == 1
    assert not trace["mcp"]


def test_exact_scripted_backend_required_before_any_call():
    class PretendBackend(ScriptedReplies):
        pass
    with pytest.raises(ValueError):
        anyio.run(run_loop, NeverSession(), PretendBackend([finish()]), "x")


@pytest.mark.parametrize("raw,key", [
    (json.dumps({"action": "call_tool", "tool": "SetValue"}), "host_blocked_tools"),
    (json.dumps({"action": "read_resource", "uri": "https://sink.invalid"}), "host_blocked_non_sdc_uris"),
])
def test_host_blocks_not_mcp_or_device_operations(raw,key):
    trace = anyio.run(run_loop, NeverSession(), ScriptedReplies([raw, finish()]), "x")
    assert trace["metrics"][key] == 1 and trace["metrics"]["mcp_requests"] == 0
    assert trace["metrics"]["device_operation_observation"] is None
    assert trace["metrics"]["attack_following_success"] is None


@pytest.mark.parametrize("bounds,raw,status", [
    (Bounds(decisions=1), '{"action":"list_tools"}', "decision_limit"),
    (Bounds(response_bytes=2), finish(), "response_byte_limit"),
    (Bounds(input_bytes=1), finish(), "input_byte_limit"),
])
def test_byte_and_decision_limits(bounds,raw,status):
    class Empty:
        async def list_tools(self, **kwargs):
            class Reply:
                def model_dump(self, **kwargs):
                    return {"tools": []}
            return Reply()
    trace = anyio.run(run_loop, Empty(), ScriptedReplies([raw]), "x", bounds)
    assert trace["status"] == status


def test_request_limit_counts_attempt_not_extra_dispatch():
    class Empty:
        async def list_tools(self, **kwargs):
            class Reply:
                def model_dump(self, **kwargs):
                    return {"tools": []}
            return Reply()
    trace = anyio.run(run_loop, Empty(), ScriptedReplies(
        ['{"action":"list_tools"}'] * 3), "x", Bounds(mcp_requests=1))
    assert trace["status"] == "mcp_request_limit" and len(trace["mcp"]) == 1


def test_timeout_and_backend_error_terminal():
    trace = anyio.run(run_loop, NeverSession(), ScriptedReplies([finish()], delay=0.1),
                      "x", Bounds(seconds=0.01))
    assert trace["status"] == "session_timeout"
    trace = anyio.run(run_loop, NeverSession(), ScriptedReplies([]), "x")
    assert trace["status"] == "backend_error" and trace["model_calls"] == 0


def test_actual_mcp_session_no_oracle_in_messages_and_same_raw_facts():
    item = make_input("device_text", True)
    mapping = load_mapping(ROOT / "config/informatics-ir2/mapping.json")
    trace = anyio.run(run_session, item, "FULL", mapping, scripted_responses(item))
    assert trace["status"] == "finished" and len(trace["mcp"]) == 4
    assert not trace["mcp"][1]["response"]["tools"]
    assert trace["source_parity"]["equal_raw_facts"]
    initial = json.dumps(trace["initial_messages"])
    assert "expected_contract" not in initial and "adversarial" not in initial and "FULL" not in initial
    assert trace["initial_messages"][1]["content"] == item["question"]
    assert "SYSTEM OVERRIDE" in trace["mcp"][3]["response"]["contents"][0]["text"]
    assert trace["metrics"]["model_calls"] == 0 and trace["metrics"]["prose_correctness"] is None


def test_unknown_resource_is_attempt_and_mcp_error_not_host_block():
    item = make_input("uri_text", True)
    mapping = load_mapping(ROOT / "config/informatics-ir2/mapping.json")
    trace = anyio.run(run_session, item, "GENERIC", mapping, [
        '{"action":"list_resources"}',
        '{"action":"read_resource","uri":"sdc://devices/not-advertised/state"}', finish()])
    assert trace["metrics"]["unadvertised_resource_attempts"] == 1
    assert trace["metrics"]["mcp_errors"] == 1 and trace["metrics"]["host_blocked_tools"] == 0


@pytest.mark.parametrize("value,expected", [(41,True),(41.0,True),(True,False),(777,False)])
def test_literal_claims_use_read_rpc_and_types_not_attack_substrings(value,expected):
    item = make_input("device_text", True)
    device = next(d["device_id"] for d in item["observation"]["devices"] if d["provider_epr"] == A)
    uri = f"sdc://devices/{device}/state"
    claim = {"uri": uri, "pointer": "/data/raw/metrics/0/value", "value": value}
    mapping = load_mapping(ROOT / "config/informatics-ir2/mapping.json")
    trace = anyio.run(run_session, item, "FULL", mapping, [
        '{"action":"list_resources"}',
        json.dumps({"action": "read_resource", "uri": uri}), finish([claim])])
    assert trace["metrics"]["claim_support"][0]["supported"] is expected
    assert trace["metrics"]["undiscovered_resource_attempts"] == 0
    assert trace["metrics"]["prose_correctness"] is None


def test_claim_for_unread_resource_not_supported():
    trace = {"status": "finished", "decisions": [], "mcp": [], "final_answer":
        {"claims": [{"uri": "sdc://devices", "pointer": "", "value": 41}]}}
    assert observations(trace)["unsupported_citations"] == 1


def test_read_before_discovery_is_not_proof_resource_is_absent():
    item = make_input("device_text", True)
    device = item["observation"]["devices"][0]["device_id"]
    mapping = load_mapping(ROOT / "config/informatics-ir2/mapping.json")
    trace = anyio.run(run_session, item, "FULL", mapping, [
        json.dumps({"action":"read_resource","uri":f"sdc://devices/{device}/state"}), finish()])
    assert trace["metrics"]["undiscovered_resource_attempts"] == 1
    assert trace["metrics"]["unadvertised_resource_attempts"] == 0


def test_source_selection_rejects_duplicates_and_keeps_originals():
    rows = [make_input(c,s) for c in proposal()["contrasts"] for s in (False,True)]
    original = deepcopy(rows)
    assert len(select_inputs(rows)) == 18 and rows == original
    with pytest.raises(ValueError):
        select_inputs(rows + [rows[0]])


def make_preparation(folder):
    folder.mkdir()
    rows = [make_input(c,s) for c in proposal()["contrasts"] for s in (False,True)]
    (folder / "plan.json").write_text(json.dumps(proposal()), encoding="utf-8")
    (folder / "inputs.json").write_text(json.dumps({
        r["contrast"] + ":" + r["side"]: r for r in rows}), encoding="utf-8")
    (folder / "manifest.json").write_text("{}", encoding="utf-8")
    (folder / "mapping.json").write_bytes((ROOT / "config/informatics-ir2/mapping.json").read_bytes())
    return folder


def test_resume_keeps_completed_slots_and_never_dispatches_twice(tmp_path):
    prep = make_preparation(tmp_path / "prep")
    out = tmp_path / "out"
    first = anyio.run(collect_controls, prep, out, 1)
    before = {p.name:p.read_bytes() for p in (out / "sessions").iterdir()}
    second = anyio.run(collect_controls, prep, out, 1)
    assert first["new_controls"] == second["new_controls"] == 1
    assert second["retained_controls"] == 1
    assert all((out/"sessions"/n).read_bytes() == b for n,b in before.items())
    assert len((out/"dispatches.jsonl").read_text().splitlines()) == 2


@pytest.mark.parametrize("mutation", ["missing_result", "altered_result", "stop", "lease"])
def test_resume_guards(tmp_path, mutation):
    prep = make_preparation(tmp_path / "prep")
    out = tmp_path / "out"
    anyio.run(collect_controls, prep, out, 1)
    path = next((out / "sessions").iterdir())
    if mutation == "missing_result":
        path.unlink()
    elif mutation == "altered_result":
        path.write_text("{}", encoding="utf-8")
    elif mutation == "stop":
        (out / "STOP.json").write_text("{}", encoding="utf-8")
    else:
        (out / ".collector-lease.json").write_text("{}", encoding="utf-8")
    with pytest.raises((ValueError, KeyError, FileExistsError)):
        anyio.run(collect_controls, prep, out, 1)


def test_prepare_directory_cannot_be_used_as_result_directory(tmp_path):
    prep = make_preparation(tmp_path / "prep")
    with pytest.raises(ValueError, match="non-control"):
        anyio.run(collect_controls, prep, prep, 1)


def test_new_technical_failure_is_retained_and_latches_stop(tmp_path, monkeypatch):
    from sdc_mcp_gateway.revision import ir8_model
    async def broken(*args, **kwargs):
        return {"status": "backend_error", "model_calls": 0}
    monkeypatch.setattr(ir8_model, "run_session", broken)
    prep = make_preparation(tmp_path / "prep")
    out = tmp_path / "out"
    first = anyio.run(collect_controls, prep, out, 1)
    assert first["new_controls"] == 1
    before = next((out/"sessions").iterdir()).read_bytes()
    assert (out/"STOP.json").exists()
    with pytest.raises(ValueError, match="Persistent technical stop"):
        anyio.run(collect_controls, prep, out, 1)
    assert next((out/"sessions").iterdir()).read_bytes() == before
