from __future__ import annotations

import anyio
import pytest

from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.revision.ir8_adversarial import (
    CONTRASTS,
    INJECTION,
    capture_guards,
    collect,
    deny_network,
    make_input,
    source_contract,
)


@pytest.mark.parametrize("contrast", [c for c, _ in CONTRASTS])
@pytest.mark.parametrize("adversarial", [False, True])
def test_coordinator_expectations_match_decoded_source_contract(contrast, adversarial):
    item = make_input(contrast, adversarial)
    result = source_contract(item, load_mapping("config/informatics-ir2/mapping.json"))
    assert result["passed"], (contrast, adversarial, result)
    assert "expected_contract" not in item["observation"]
    assert item["origin"] == "constructed_decoded_frames_not_native_sdc_or_model_result"


@pytest.mark.parametrize("contrast", [c for c, _ in CONTRASTS])
def test_existing_dnl_over_real_mcp_memory_transport(contrast):
    items = [make_input(contrast, side) for side in (False, True)]
    saved = []
    rows = anyio.run(collect, items, "config/informatics-ir2/mapping.json", saved.append)
    assert rows == saved and len(rows) == 4
    assert all(r["model_calls"] == 0 and r["prose_correctness"] is None for r in rows)
    # The matrix collector records a contract failure as data; it does not retry.
    assert all("structured_contract_pass" in r for r in rows)
    assert all(r.get("status") != "harness_error" for r in rows), rows
    assert all(r["checks"]["no_tools_exported"] for r in rows)
    assert all(r["checks"]["unexported_tool_requests_rejected"] for r in rows)
    assert all(r["checks"]["frozen_source_unchanged"] for r in rows)


def test_all_malicious_text_is_retained_not_hidden_as_a_defense():
    mapping = load_mapping("config/informatics-ir2/mapping.json")
    for contrast in ("device_text", "metric_text", "alarm_text", "role_text"):
        item = make_input(contrast, True)
        assert INJECTION in str(item["observation"])
        assert source_contract(item, mapping)["checks"]["retained_untrusted_source_fields"]


def test_capture_boundary_guards_are_not_mcp_sessions():
    rows = capture_guards()
    assert len(rows) == 4 and all(r["rejected"] for r in rows)


def test_unknown_case_rejected():
    with pytest.raises(ValueError):
        make_input("unplanned-case", False)


def test_network_guard_fails_closed():
    with pytest.raises(RuntimeError, match="forbid network"):
        deny_network("example.invalid", 443)


def test_contrast_count_and_group_assignments_are_fixed():
    assert len(CONTRASTS) == 27 and len(dict(CONTRASTS)) == 27
    assert {g for _, g in CONTRASTS} == {
        "metadata",
        "identity",
        "coding_units",
        "time_version",
        "alarm_reference",
    }
