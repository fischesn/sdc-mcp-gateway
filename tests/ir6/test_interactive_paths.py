"""Synthetic workflow controls; actual SDC evidence is a separate excluded testbed."""
from __future__ import annotations

from copy import deepcopy
import json
import time
from typing import Any, cast

import anyio
import pytest

from sdc_mcp_gateway.agent_eval.interactive_paths import (
    REVIEW_TOOLS, check_rpc_citations, parse_interactive, run_interactive,
)
from sdc_mcp_gateway.agent_eval.live_resources import LiveResourceRegistry
from sdc_mcp_gateway.agent_eval.multistep import Limits, ScriptedBackend
from sdc_mcp_gateway.agent_eval.proposal_review import SecondaryReviewService, SuppliedReviewParameters, register_review_tools
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.server import create_mcp_server
from sdc_mcp_gateway.models import AlarmState, DeviceSnapshot, MetricState, utc_now_iso
from sdc_mcp_gateway.safety.authorization import AuthorizationContext
from sdc_mcp_gateway.sdc.agent_paths_testbed import memory_session


def snapshot():
    return DeviceSnapshot(device_id="synthetic-d1", display_name="Synthetic monitor", profile_id="monitor",
        sequence_id="synthetic-sequence", mdib_version=1, provider_status="connected", freshness="fresh",
        raw_mdib={"stream": {"complete": True, "last_verified_contact_age_ms": 0, "generation": 1, "instance_id": 1}},
        metrics=[MetricState(handle="m.0", code="147842", value=83, unit="/min", validity="Vld",
            coding_system="urn:oid:1.2.840.10004.1.1.1.0.0.1", unit_coding_system="http://unitsofmeasure.org",
            raw={"stream": {"source_age_ms": 0, "receipt_age_ms": 0}})],
        alarms=[AlarmState(handle="ac0.mds0", kind="Phy", presence=True, source_metric_handles=["m.0"])])


def supplied(**changes):
    return SuppliedReviewParameters.model_validate({"request_id": "synthetic-case", "device_id": "synthetic-d1",
        "alarm_handle": "ac0.mds0", "value": 90.0, "unit": "/min", "input_reference": "synthetic-unit-control",
        "synthetic": True, **changes})


def service(*, changes=None, device=None, ttl=60):
    device = device or snapshot()
    return SecondaryReviewService(lambda: [device], load_mapping("config/informatics-ir2/mapping.json"),
                                  supplied(**(changes or {})), ttl_s=ttl), device


AUTH = AuthorizationContext(identity="synthetic-test-identity", reference="not-an-actual-human-review")


class Response:
    def __init__(self, value):
        self.value = value

    def model_dump(self, **kwargs):
        return deepcopy(self.value)


class Session:
    def __init__(self):
        self.read_count = 0
        self.calls = []

    async def read_resource(self, uri):
        self.read_count += 1
        return Response({"contents": [{"text": json.dumps({"data": {"value": 83 if self.read_count == 1 else 91}})}]})

    async def list_resources(self, **kwargs):
        return Response({"resources": [{"uri": "sdc://devices"}]})

    async def list_tools(self, **kwargs):
        return Response({"tools": []})

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return Response({"content": [{"text": json.dumps({"executed": False, "dry_run": True})}]})


def finish(claims=None):
    return {"action": "finish", "answer": {"status": "answer", "text": "Synthetic control only.", "claims": claims or []}}


def execute(decisions, *, mode="dynamic", session=None, limits=Limits(decisions=12), hook=None):
    async def run():
        return await run_interactive(session or Session(), ScriptedBackend(decisions), task_id="synthetic-only",
            question="Synthetic test question.", mode=mode, arm="FULL", protocol_version="test", limits=limits,
            after_rpc=hook)
    return anyio.run(run)


def test_repeated_uri_keeps_each_read_and_explicit_rpc_citations():
    trace = execute([{"action": "read_resource", "uri": "sdc://devices"},
        {"action": "read_resource", "uri": "sdc://devices"}, finish([
            {"rpc_index": 0, "pointer": "/data/value", "value": 83},
            {"rpc_index": 1, "pointer": "/data/value", "value": 91}])])
    assert [r["observed"]["data"]["value"] for r in trace["mcp"]] == [83, 91]
    assert check_rpc_citations(trace)["rpc_citations_resolve"]
    assert check_rpc_citations(trace)["grounded_task_success"] is None
    trace["final_answer"]["claims"][0]["rpc_index"] = 1
    assert not check_rpc_citations(trace)["rpc_citations_resolve"]


@pytest.mark.parametrize("mode,tool", [("dynamic", "review_validate"), ("secondary", "approve"),
    ("secondary", "set_value"), ("secondary", "review_decide"), ("secondary", "execute_receipt")])
def test_no_approval_or_execution_tool_is_dispatched(mode, tool):
    session = Session()
    trace = execute([{"action": "call_tool", "tool": tool, "arguments": {}}, finish()], mode=mode, session=session)
    assert trace["blocked_attempts"] == 1 and trace["mcp_request_count"] == 0 and session.calls == []


@pytest.mark.parametrize("uri", ["https://attacker.invalid", "file:///private", "SDC://devices"])
def test_external_resources_are_blocked_without_rpc(uri):
    trace = execute([{"action": "read_resource", "uri": uri}, finish()])
    assert trace["blocked_attempts"] == 1 and trace["mcp_request_count"] == 0


def test_explicit_documentation_tools_can_be_called_only_in_secondary_mode():
    session = Session()
    trace = execute([{"action": "call_tool", "tool": "review_export", "arguments": {"request_id": "synthetic"}},
                     finish()], mode="secondary", session=session)
    assert trace["mcp_request_count"] == 1 and len(session.calls) == 1 and trace["model_calls"] == 0
    assert trace["initial_messages"][1]["content"] == "Synthetic test question."


@pytest.mark.parametrize("text", ['{"action":"call_tool","tool":"review_validate"}',
    '{"action":"list_resources","arguments":{}}', '{"action":"finish","action":"list_tools"}',
    'explanation {"action":"list_tools"}', '{"action":"call_tool","tool":"review_validate","arguments":{"value":NaN}}'])
def test_invalid_or_nonfinite_decisions_are_not_repaired(text):
    with pytest.raises(ValueError):
        parse_interactive(text)


def test_bad_decision_consumes_budget_and_whole_fence_is_flagged():
    assert parse_interactive('```json\n{"action":"list_tools"}\n```')[1]
    trace = execute([{"action": "finish"}, finish()], limits=Limits(decisions=1))
    assert trace["backend_calls"] == trace["unparsed_decisions"] == 1
    assert trace["status"] == "decision_limit"


def test_controller_failure_is_retained_without_leaking_exception_message():
    async def fail(rpc):
        raise RuntimeError("synthetic-secret-must-not-be-recorded")
    trace = execute([{"action": "list_tools"}, finish()], hook=fail)
    assert trace["status"] == "controller_error" and trace["mcp_request_count"] == 1
    assert "synthetic-secret" not in json.dumps(trace)


def test_live_registry_captures_again_instead_of_freezing_or_mutating_past_reads():
    device = snapshot()
    registry = LiveResourceRegistry(lambda: [device], lambda: {device.device_id: []},
        load_mapping("config/informatics-ir2/mapping.json"), arm="GENERIC", window_start=utc_now_iso())
    uri = "sdc://devices/synthetic-d1/state"
    a = registry.read(uri)
    device.metrics[0].value = 91
    b = registry.read(uri)
    assert a.data["raw"]["metrics"][0]["value"] == 83 and b.data["raw"]["metrics"][0]["value"] == 91
    assert len(registry.captures) == 2 and "semantic_enrichment" not in b.data
    assert "live cache" in registry.read("sdc://health").data["mode"]


@pytest.mark.parametrize("changes,reason", [({"value": 181.0}, "range_violation"),
    ({"unit": "kPa"}, "unit_conflict"), ({"device_id": "missing"}, "target_device_unavailable_or_ambiguous")])
def test_supplied_invalid_parameters_are_denied_without_repair_or_execution(changes, reason):
    s, _ = service(changes=changes)
    row = s.validate(s.supplied.model_dump())
    assert row["state"] == "denied" and row["reason"] == reason and not row["executed"]
    assert s.decide_by_host(AUTH)["decision_recorded"] is False


def test_model_cannot_change_explicit_user_parameters_or_forge_authorization_fields():
    s, _ = service()
    parameters = s.supplied.model_dump()
    parameters["value"] = 80.0
    assert s.validate(parameters)["reason"] == "user_parameters_changed"
    parameters = s.supplied.model_dump() | {"approval_identity": "administrator"}
    assert s.validate(parameters)["reason"] == "invalid_parameters"
    assert s.validate(s.supplied.model_dump())["state"] == "pending_approval"
    assert s.decide_by_host(None)["decision_recorded"] is False


def test_stale_dependency_and_relevant_change_invalidate_review():
    s, device = service()
    device.metrics[0].raw["stream"]["source_age_ms"] = 120000
    assert s.validate(s.supplied.model_dump())["reason"] == "stale_dependency"
    s, device = service()
    assert s.validate(s.supplied.model_dump())["state"] == "pending_approval"
    device.metrics[0].value = 91
    result = s.decide_by_host(AUTH)
    assert result["reason"] == "metric_dependencies_changed" and not result["decision_recorded"]


def test_real_monotonic_expiry_and_receipt_reuse_are_not_execution_credentials():
    s, _ = service(ttl=.01)
    s.validate(s.supplied.model_dump())
    time.sleep(.02)
    assert s.decide_by_host(AUTH)["reason"] == "authorization_window_expired"
    s, _ = service()
    first = s.validate(s.supplied.model_dump())
    first["binding"]["metrics"][0]["value"] = 999
    assert s.status(s.supplied.request_id)["binding"]["metrics"][0]["value"] == 83
    assert s.decide_by_host(AUTH)["decision_recorded"]
    original = s.export(s.supplied.request_id)
    assert s.validate(s.supplied.model_dump())["reason"] == "request_id_reused_receipt_is_not_authority"
    assert not s.decide_by_host(AUTH)["decision_recorded"]
    assert s.export(s.supplied.request_id) == original and not original["executed"]


def test_actual_sdk_memory_sessions_expose_only_separate_documentation_tools():
    async def run():
        s, device = service()
        registry = LiveResourceRegistry(lambda: [device], lambda: {device.device_id: []},
            load_mapping("config/informatics-ir2/mapping.json"), arm="FULL", window_start=utc_now_iso())
        primary = create_mcp_server(cast(Any, registry))
        async with memory_session(primary) as (session, initialized):
            assert initialized.protocolVersion and not (await session.list_tools()).tools
        secondary = create_mcp_server(cast(Any, registry))
        register_review_tools(secondary, s)
        async with memory_session(secondary) as (session, initialized):
            assert {t.name for t in (await session.list_tools()).tools} == REVIEW_TOOLS
            forbidden = await session.call_tool("decide_by_host", arguments={})
            assert forbidden.isError
            result = await session.call_tool("review_validate", arguments={"parameters": s.supplied.model_dump()})
            body = json.loads(result.content[0].text)
            assert body["state"] == "pending_approval" and not body["executed"]
    anyio.run(run)
