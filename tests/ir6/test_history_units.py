"""Excluded synthetic controls for source-bound metric-history wording."""
from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace

import anyio
import pytest

from sdc_mcp_gateway.agent_eval.deterministic_baseline import run_deterministic
from sdc_mcp_gateway.agent_eval.domain_rules import MDC, UCUM
from sdc_mcp_gateway.agent_eval.frozen_resources import FrozenObservation, FrozenResourceRegistry
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.models import DeviceSnapshot, MetricState

START = "2026-11-19T09:00:00Z"
END = "2026-11-19T09:00:05Z"
MISSING = object()
QUESTIONS = (
    'Describe the observed {quantity} sequence on "Unit-Monitor" within the supplied window.',
    'Describe the temporal ordering of {quantity} updates and alarm "ac0.mds0" on "Unit-Monitor".',
)


class Result:
    def __init__(self, data, **attributes):
        self.data = data
        self.__dict__.update(attributes)

    def model_dump(self, **kwargs):
        return deepcopy(self.data)


class HistorySession:
    def __init__(self, units, *, code="147842", unit_system=UCUM, unit_version=None,
                 history_code_system=MDC):
        history = []
        for index, (value, unit) in enumerate(zip((61, 72, 84), units, strict=True)):
            entity = {"kind": "metric", "handle": "m.0", "state_version": index,
                      "code": code, "coding_system": history_code_system,
                      "coding_system_version": None, "value": value,
                      "unit_coding_system": unit_system, "unit_coding_system_version": unit_version}
            if unit is not MISSING:
                entity["unit"] = unit
            entities = [entity]
            if index in (0, 2):
                entities.insert(0, {"kind": "alert", "handle": "ac0.mds0",
                                    "state_version": index, "presence": index == 2})
            history.append({"sequence_id": "unit-sequence", "received_mono": index,
                            "received_at": f"2026-11-19T09:00:0{index + 1}Z", "entities": entities})
        # Deliberately different from history: a fallback to current units is wrong.
        device = DeviceSnapshot(device_id="a", display_name="Unit-Monitor", provider_epr="urn:a",
                                profile_id="monitor", provider_status="connected", freshness="fresh",
                                metrics=[MetricState(handle="m.0", code=code, coding_system=MDC,
                                    value=999, unit="never-from-current-state", unit_coding_system=UCUM)])
        self.observation = FrozenObservation.capture(
            [device], {"a": history}, captured_at=END, evaluation_time=END, window_start=START)
        self.registry = FrozenResourceRegistry(
            self.observation, load_mapping("config/informatics-ir2/mapping.json"), "GENERIC")

    async def list_resources(self, cursor=None):
        rows = self.registry.list_resource_descriptors()
        return Result({"resources": [r.model_dump() for r in rows]}, resources=rows, nextCursor=None)

    async def read_resource(self, uri):
        text = json.dumps(self.registry.read(str(uri)).model_dump())
        return Result({"contents": [{"text": text}]}, contents=[SimpleNamespace(text=text)])


def execute(intent, units, *, quantity="heart rate", **options):
    session = HistorySession(units, **options)
    before = session.observation.serialized
    trace = anyio.run(run_deterministic, session, QUESTIONS[intent].format(quantity=quantity))
    assert trace["status"] == "finished" and trace["final_answer"]["status"] == "answer"
    assert session.observation.serialized == before
    assert trace["model_calls"] == 0 and trace["main_campaign"] is False
    return trace


@pytest.mark.parametrize("intent", (0, 1))
@pytest.mark.parametrize("quantity,code,unit", (
    ("heart rate", "147842", "/min"),
    ("oxygen saturation", "150456", "%"),
    ("body temperature", "150364", "Cel"),
))
def test_each_history_value_uses_its_own_source_unit(intent, quantity, code, unit):
    trace = execute(intent, [unit] * 3, quantity=quantity, code=code)
    text = trace["final_answer"]["text"]
    for value in (61, 72, 84):
        assert f"metric {value} {unit} (received " in text
    assert "never-from-current-state" not in text and "999" not in text
    assert "unverified" not in text and "unavailable" not in text
    assert trace["wording_version"] == "ir6-dnl-event-units-1"
    claims = trace["final_answer"]["claims"]
    unit_claims = [c for c in claims if c["pointer"].endswith("/unit")]
    assert len(unit_claims) == 3 and all(c["value"] == unit for c in unit_claims)
    assert all(c["uri"].endswith("/history") for c in unit_claims)


@pytest.mark.parametrize("intent", (0, 1))
@pytest.mark.parametrize("unit", (MISSING, None, "", " "))
def test_missing_history_units_are_not_inferred_from_the_question_or_current_state(intent, unit):
    trace = execute(intent, [unit] * 3)
    text = trace["final_answer"]["text"]
    assert text.count("source unit unavailable; no unit inferred") == 3
    assert "/min" not in text and "never-from-current-state" not in text
    if unit is MISSING:
        assert not any(c["pointer"].endswith("/unit") for c in trace["final_answer"]["claims"])


@pytest.mark.parametrize("intent", (0, 1))
@pytest.mark.parametrize("options,unit", (
    ({}, "kPa"), ({"unit_system": "urn:unknown"}, "/min"),
    ({"unit_version": "unsupported"}, "/min"),
    ({"history_code_system": "urn:unknown"}, "/min"),
))
def test_incompatible_or_unqualified_units_are_reported_not_converted(intent, options, unit):
    trace = execute(intent, [unit] * 3, **options)
    text = trace["final_answer"]["text"]
    assert text.count("source unit unverified or incompatible; no conversion") == 3
    for value in (61, 72, 84):
        assert f"metric {value} {unit} " in text
    if unit == "kPa":
        assert "/min" not in text


@pytest.mark.parametrize("intent", (0, 1))
def test_units_are_attached_per_event_not_as_a_blanket_series_label(intent):
    text = execute(intent, ["/min", None, "kPa"])["final_answer"]["text"]
    assert "metric 61 /min (received " in text
    assert "metric 72 (source unit unavailable; no unit inferred)" in text
    assert "metric 84 kPa (source unit unverified or incompatible; no conversion)" in text


def test_alarm_booleans_receipt_ties_and_causal_qualification_are_unchanged():
    text = execute(1, ["/min"] * 3)["final_answer"]["text"]
    assert "alarm False (received 2026-11-19T09:00:01Z)" in text
    assert "metric 61 /min (received 2026-11-19T09:00:01Z)" in text
    assert "alarm True (received 2026-11-19T09:00:03Z)" in text
    assert "metric 84 /min (received 2026-11-19T09:00:03Z)" in text
    assert "False /min" not in text and "True /min" not in text
    assert text.endswith("Receipt timestamps describe observation ordering only; equal timestamps are not ordered and temporal association does not establish causation.")


def test_bounded_sequence_caveat_is_unchanged():
    text = execute(0, ["/min"] * 3)["final_answer"]["text"]
    assert text.endswith("This is not a continuous signal or a complete pre-window history.")
