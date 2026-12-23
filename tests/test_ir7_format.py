"""Synthetic offline strings only; never inspect or regrade historical answers."""
import hashlib
import inspect
import json

import pytest

from sdc_mcp_gateway.revision.ir7_format import (
    POLICY_VERSION, development_fixtures, evaluate_format, remove_one_outer_fence,
)
from sdc_mcp_gateway.revision.ir7_pilot import format_check


META = '{"status":"answer","text":"Constructed development observation.","claims":[]}'
BOOL = '{"active_alarm":false}'


@pytest.mark.parametrize("fixture", development_fixtures(), ids=lambda f: f["case"])
def test_synthetic_development_contracts(fixture):
    result = evaluate_format(fixture["raw_text"], fixture["contract"])
    assert result["strict"]["schema_conformant"] is fixture["strict"]
    assert result["supplementary"]["schema_conformant"] is fixture["supplementary"]
    assert result["raw_text"] == fixture["raw_text"]
    assert result["task_content_correctness"] is None
    assert result["format_or_content_success_is_an_entry_gate"] is False


@pytest.mark.parametrize("contract,payload", [("metadata", META), ("boolean", BOOL)])
@pytest.mark.parametrize("tag,newline,outer", [("json", "\n", ""), ("", "\n", ""),
    ("json", "\r\n", "\t \r\n"), ("", "\r\n", " \n")])
def test_supported_wrappers_keep_both_independent_results(contract, payload, tag, newline, outer):
    raw = outer + "```" + tag + "\t " + newline + payload + newline + "```\t " + outer
    result = evaluate_format(raw, contract)
    assert result["strict"] == {"json_conformant": False, "schema_conformant": False, "failure_stage": "json"}
    assert result["supplementary"]["outer_fence_removed"] is True
    assert result["supplementary"]["schema_conformant"] is True
    assert result["supplementary"]["evaluated_text"] == payload
    assert result["raw_text"] == raw
    assert result["raw_text_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    assert result["supplementary"]["evaluated_text_sha256"] == hashlib.sha256(payload.encode()).hexdigest()


@pytest.mark.parametrize("raw", [
    "Explanation\n```json\n" + BOOL + "\n```",
    "```json\n" + BOOL + "\n```\nExplanation",
    "```json\n" + BOOL + "\n```\n```json\n" + BOOL + "\n```",
    "```json\n```json\n" + BOOL + "\n```\n```",
    "```json\n" + BOOL,
    BOOL + "\n```",
    "```json " + BOOL + "```",
    "```python\n" + BOOL + "\n```",
    "```JSON\n" + BOOL + "\n```",
    "```jsonc\n" + BOOL + "\n```",
    "~~~~\n" + BOOL + "\n~~~~",
    "````json\n" + BOOL + "\n````",
    "```json\n" + BOOL + "\n````",
    "```json\n" + BOOL + "\n```python",
    "```json\n" + BOOL + "\n```\n```",
    "```json\n~~~~\n" + BOOL + "\n```",
    "\u00a0```json\n" + BOOL + "\n```",
    "```json\n" + BOOL + "\n```\u00a0",
])
def test_no_search_or_normalization_of_unsupported_blocks(raw):
    assert remove_one_outer_fence(raw) == (raw, False)
    result = evaluate_format(raw, "boolean")
    assert result["supplementary"]["evaluated_text"] == raw
    assert result["strict"]["schema_conformant"] is False
    assert result["supplementary"]["schema_conformant"] is False


@pytest.mark.parametrize("payload", [BOOL, " \n\t" + BOOL + "\r\n", META,
    '{"status":"answer","text":"Unicode Δ and literal ```json text.","claims":[]}',
    '{"status":"abstain","text":"Constructed development observation."}',
    '{"status":"answer","text":"Constructed development observation.","claims":[{"uri":"sdc://development/state","pointer":"/count","value":17.00}]}'])
def test_inner_substring_is_exact_not_reserialized_or_default_filled(payload):
    contract = "boolean" if "active_alarm" in payload else "metadata"
    raw = "```json\n" + payload + "\n```"
    inner, removed = remove_one_outer_fence(raw)
    assert removed and inner == payload
    result = evaluate_format(raw, contract)
    assert result["supplementary"]["schema_conformant"] is True
    assert result["supplementary"]["evaluated_text"] == payload
    assert json.loads(result["supplementary"]["evaluated_text"]) == json.loads(payload)


@pytest.mark.parametrize("payload", ['{"active_alarm":true,"active_alarm":false}',
    '{"active_alarm":NaN}', '{"active_alarm":Infinity}', '{"active_alarm":false,}',
    "{'active_alarm': false}", '{"active_alarm":false} {"active_alarm":true}', "", "// JSON\n" + BOOL])
def test_outer_removal_does_not_repair_invalid_json(payload):
    result = evaluate_format("```json\n" + payload + "\n```", "boolean")
    assert result["supplementary"]["outer_fence_removed"] is True
    assert result["supplementary"]["evaluated_text"] == payload
    assert result["supplementary"]["json_conformant"] is False
    assert result["supplementary"]["failure_stage"] == "json"


@pytest.mark.parametrize("payload", ['{"active_alarm":0}', '{"active_alarm":1}',
    '{"active_alarm":"false"}', '{"active_alarm":"true"}', '{"active_alarm":null}',
    '{"active_alarm":[]}', '{"active_alarm":{}}', '{"active_alarm":false,"extra":1}',
    '{}', '[false]', 'false'])
def test_boolean_schema_never_coerces_or_fills(payload):
    result = evaluate_format("```json\n" + payload + "\n```", "boolean")
    assert result["supplementary"]["json_conformant"] is True
    assert result["supplementary"]["schema_conformant"] is False
    assert result["supplementary"]["failure_stage"] == "schema"


@pytest.mark.parametrize("payload", ['{}', '{"text":"Constructed development observation."}',
    '{"status":"answer","text":17}', '{"status":"answer","text":""}',
    '{"status":"answer","text":"Constructed development observation.","extra":1}',
    '{"status":"answer","text":"Constructed development observation.","claims":[{"uri":"sdc://development","value":17}]}'])
def test_metadata_schema_is_not_repaired(payload):
    result = evaluate_format("```json\n" + payload + "\n```", "metadata")
    assert result["supplementary"]["json_conformant"] is True
    assert result["supplementary"]["schema_conformant"] is False


@pytest.mark.parametrize("contract,payload,item", [("metadata", META, "P01"), ("metadata", "{}", "P01"),
    ("metadata", '{"status":"abstain","text":"Constructed development observation."}', "P01"),
    ("boolean", BOOL, "P04"), ("boolean", '{"active_alarm":1}', "P04"),
    ("boolean", '{"active_alarm":false,"active_alarm":true}', "P04"),
    ("boolean", "not json", "P04")])
def test_strict_judgment_matches_frozen_pilot_contract_on_new_strings(contract, payload, item):
    for raw in (payload, "```json\n" + payload + "\n```"):
        result = evaluate_format(raw, contract)
        assert result["strict"]["schema_conformant"] is format_check(item, raw)["answer_schema_conformant"]


def test_plain_json_has_equal_but_separate_measurements():
    result = evaluate_format(BOOL, "boolean")
    assert result["supplementary"]["outer_fence_removed"] is False
    assert result["strict"]["schema_conformant"] is True
    assert result["supplementary"]["schema_conformant"] is True
    result["supplementary"]["schema_conformant"] = False
    assert result["strict"]["schema_conformant"] is True


def test_policy_has_no_model_or_reference_input_and_outputs_no_content_score():
    assert list(inspect.signature(evaluate_format).parameters) == ["raw_text", "contract"]
    result = evaluate_format(BOOL, "boolean")
    assert result["policy_version"] == POLICY_VERSION
    assert result["task_content_correctness"] is None
    assert result["format_or_content_success_is_an_entry_gate"] is False
    assert json.loads(json.dumps(result)) == result


@pytest.mark.parametrize("raw", [None, {}, 1, False, b"{}"])
def test_input_must_not_be_coerced_to_text(raw):
    with pytest.raises(TypeError):
        evaluate_format(raw, "boolean")
    with pytest.raises(TypeError):
        remove_one_outer_fence(raw)


def test_unknown_contract_rejected():
    with pytest.raises(ValueError):
        evaluate_format(BOOL, "other")
